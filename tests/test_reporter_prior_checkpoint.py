"""Synthetic-only checkpoint tests. No production IDs, values, or provenance."""
import base64
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent
if not (ROOT / 'scripts/reporter_delivery.py').exists():
    ROOT = ROOT.parent
WRAPPER = ROOT / 'scripts/reporter_prior_checkpoint.py'
if not WRAPPER.exists():
    WRAPPER = ROOT / 'reporter_prior_checkpoint.py'
wrapper_spec = importlib.util.spec_from_file_location('reporter_prior_checkpoint', WRAPPER)
wrapper = importlib.util.module_from_spec(wrapper_spec)
wrapper_spec.loader.exec_module(wrapper)
spec = importlib.util.spec_from_file_location('synthetic_delivery_fixtures', ROOT / 'tests/test_reporter_delivery.py')
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)
gate = wrapper.load_helper(ROOT / 'scripts/reporter_delivery.py')
CHAT = 'synthetic-report-chat'
AUTOMATION = 'synthetic-automation'
START = '2026-10-31T03:59:30+00:00'
NOW = fixtures.NOW


def raw(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.old = fixtures.make_packet(9)
        self.original = fixtures.result_for(self.old)
        self.original.update(chat_ref={'type': 'chatgpt', 'id': CHAT},
                             scheduled_for='2026-10-31T02:00:00Z')
        self.error = dict(run_id='synthetic-error-run', created_at='2026-10-31T03:00:00Z',
            scheduled_for='2026-10-31T03:00:00Z', chat_ref={'type': 'chatgpt', 'id': CHAT},
            content_truncated=False, is_failure_message=False,
            content_text='READ_FAILED: synthetic prior is unavailable')
        original_raw = raw(self.original)
        self.checkpoint = dict(schema=wrapper.SCHEMA, automation_id=AUTOMATION, chat_id=CHAT,
            original_result=dict(encoding='base64', content=base64.b64encode(original_raw).decode(),
                                 size_bytes=len(original_raw), sha256=wrapper.digest(original_raw)),
            allowed_stale_results=[wrapper.fingerprint(self.error)],
            required_prior_ids=self.old['acknowledgement_ids'])
        self.packet = fixtures.current_packet(14)
        self.delivered = fixtures.persisted(self.old['acknowledgement_ids'])

    def invoke(self, actual=None, checkpoint=None, **changes):
        cp = raw(self.checkpoint if checkpoint is None else checkpoint)
        args = dict(automation_id=AUTOMATION, chat_id=CHAT, started_at=START, now=NOW,
            packet_loader=lambda: self.packet, delivered_loader=lambda: self.delivered,
            quarantine_loader=lambda: [], checkpoint_loader=lambda: cp,
            checkpoint_sha256=wrapper.digest(cp))
        args.update(changes)
        return wrapper.run(gate, self.error if actual is None else actual, **args)

    def test_complete_actual_wins_without_reading_checkpoint(self):
        def forbidden():
            raise AssertionError('checkpoint must not be read on healthy path')
        result = self.invoke(self.original, checkpoint_loader=forbidden)
        self.assertEqual(result['prior_source'], 'actual_provider')
        self.assertTrue(result['ready_to_render'])

    def test_exact_stale_pointer_recovers_and_excludes_nine(self):
        result = self.invoke()
        self.assertEqual(result['prior_source'], 'pinned_checkpoint')
        self.assertTrue(result['ready_to_render'])
        self.assertEqual(len(result['plan']['report_items']), 5)
        self.assertFalse(set(result['prior_ids']) & {i['id'] for i in result['plan']['report_items']})
        self.assertEqual(result['prior_result'], self.original)

    def test_wrong_run_hash_chat_and_truncation_refused(self):
        for key, value in [('run_id', 'another-run'), ('content_text', 'READ_FAILED: changed'),
                           ('chat_ref', {'type': 'chatgpt', 'id': 'wrong-chat'}),
                           ('content_truncated', True)]:
            actual = deepcopy(self.error)
            actual[key] = value
            with self.subTest(key=key):
                result = self.invoke(actual)
                self.assertFalse(result['ready_to_render'])
                self.assertNotIn('plan', result)

    def test_checkpoint_hash_mutation_refused(self):
        self.assertNotIn('plan', self.invoke(checkpoint_sha256='0' * 64))

    def test_original_bytes_mutation_refused(self):
        cp = deepcopy(self.checkpoint)
        encoded = cp['original_result']['content']
        decoded = bytearray(base64.b64decode(encoded))
        decoded[-2] ^= 1
        cp['original_result']['content'] = base64.b64encode(decoded).decode()
        self.assertNotIn('plan', self.invoke(checkpoint=cp))

    def test_missing_persisted_id_blocks_and_keeps_recovery(self):
        self.delivered = fixtures.persisted(self.old['acknowledgement_ids'][:-1])
        result = self.invoke()
        self.assertEqual(result['status'], 'WRITE_FAILED')
        self.assertIn('recovery_suffix', result)
        self.assertNotIn('plan', result)

    def test_corrupt_packet_keeps_original_recovery(self):
        self.packet['report_items'][0]['line'] += ' damaged'
        result = self.invoke()
        self.assertFalse(result['ready_to_render'])
        recovered = dict(run_id='later-synthetic-error', created_at=NOW,
            content_truncated=False, content_text='READ_FAILED\n' + result['recovery_suffix'])
        parsed = gate.read_prior_result(recovered, '2026-10-31T05:00:00Z')
        self.assertEqual(parsed['ids'], self.old['acknowledgement_ids'])
        self.assertEqual(parsed['source_run_id'], self.original['run_id'])

    def test_unreadable_packet_keeps_original_recovery(self):
        def failure():
            raise OSError('synthetic unavailable packet')
        result = self.invoke(packet_loader=failure)
        self.assertIn('recovery_suffix', result)

    def test_current_run_and_time_overlap_refused(self):
        self.assertNotIn('plan', self.invoke(current_run_id=self.original['run_id']))
        self.assertNotIn('plan', self.invoke(self.original, started_at=self.original['created_at']))

    def test_normal_prior_requires_ack_before_render(self):
        self.delivered = fixtures.persisted(fixtures.make_packet(1, 100)['acknowledgement_ids'])
        result = self.invoke(self.original)
        self.assertIsNotNone(result['plan']['ack_receipt'])
        self.assertFalse(result['ready_to_render'])

    def test_wrong_checkpoint_scope_and_id_list_refused(self):
        for key, value in [('automation_id', 'wrong-automation'), ('chat_id', 'wrong-chat'),
                           ('required_prior_ids', self.old['acknowledgement_ids'][:-1])]:
            cp = deepcopy(self.checkpoint)
            cp[key] = value
            self.assertNotIn('plan', self.invoke(checkpoint=cp))

    def test_recovery_inner_chat_mismatch_refused(self):
        original = deepcopy(self.original)
        original['chat_ref']['id'] = 'wrong-chat'
        suffix = gate.recovery_suffix(original, START)
        actual = deepcopy(self.error)
        actual['content_text'] = 'WRITE_FAILED\n' + suffix
        self.assertNotIn('plan', self.invoke(actual))


if __name__ == '__main__':
    unittest.main()
