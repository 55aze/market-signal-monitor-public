"""Deterministic synthetic two-run replay through the candidate CLI, never a sender.

All provider/storage records below are explicitly fixture objects. Passing this
suite does not prove hosted-task delivery, scope, final rendering or run identity.
"""
from copy import deepcopy
from pathlib import Path
import hashlib
import json
import subprocess
import sys
import tempfile
import threading
import unittest

from test_reporter_bridge import bridge, gate, CASStore, OLD, NOW, NEXT, AUTO, DEST
from test_reporter_delivery import current_packet, persisted

ROOT = Path(__file__).resolve().parents[1]
BODY = ('测试，不是真实交易信号\n\n'
        '信号播报 · 隔离回放｜30m 抄底\n'
        '价格 100.0 · 涨跌 −0.25% · 1\u202f234.50 · ≤ / ≥\n'
        'Unicode: é / e\u0301 / 🧪 / 👩\u200d💻 / 全角：Ａ\n\n')


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.registry = bridge.initialize(AUTO, DEST, OLD, [], {
            'run_id': 'fixture-baseline', 'created_at': '2026-10-31T01:00:00Z',
            'content_text': '', 'content_truncated': False, 'is_failure_message': False,
        }, '2026-10-31T02:00:00Z', 'fixture-cutover')
        self.packet = current_packet()
        self.store = CASStore(self.registry)
        self.outputs = []
        self.sequence = 0
        self.evidence = self.root / 'evidence'
        self.evidence.mkdir()

    def cli(self, command, *, inputs, now=NOW, run='fixture-writer', extra=None, ok=True):
        self.sequence += 1
        d = self.root / str(self.sequence)
        d.mkdir()
        args = [sys.executable, str(ROOT / 'scripts/reporter_bridge.py'), command,
                '--automation-id', AUTO, '--destination', DEST, '--now', now,
                '--run-id', run, '--out', str(d/'output'), '--manifest-dir', str(self.evidence)]
        for key, value in inputs.items():
            path = d / key
            raw = value if isinstance(value, bytes) else value.encode() if isinstance(value, str) else bridge.encoded(value)
            path.write_bytes(raw)
            args.extend(['--' + key, str(path)])
        for key, value in (extra or {}).items():
            args.extend(['--' + key, str(value)])
        result = subprocess.run(args, capture_output=True, text=True)
        if not ok:
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse((d/'output').exists())
            return result
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('测试', result.stdout)
        self.assertNotIn('TEST000', result.stdout)
        raw = (d/'output').read_bytes()
        status = json.loads(result.stdout)
        self.assertEqual(status['sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(status['bytes'], len(raw))
        return raw

    def plan(self, registry, result=None, delivered=OLD, n=3, now=NEXT, run='fixture-reader'):
        packet = current_packet(n)
        packet['as_of'] = '2026-10-31T04:09:00Z'
        inputs = dict(registry=registry, packet=packet, delivered=delivered)
        if result is not None:
            inputs['provider-result'] = result
        return json.loads(self.cli('plan', inputs=inputs, now=now, run=run))

    def prepare(self, run='fixture-writer'):
        inputs = dict(registry=self.registry, packet=self.packet, delivered=OLD)
        decision = json.loads(self.cli('plan', inputs=inputs, run=run))
        body = BODY + '\n'.join(i['line'] for i in decision['report_items'])
        raw = self.cli('prepare', inputs=dict(registry=self.registry, packet=self.packet,
            decision=decision, body=body, **{'rendered-ids': decision['item_ids']}), run=run)
        manifest = json.loads(raw)
        did = manifest['dispatch_id']
        ref = dict(library_file_id='fixture-evidence-' + did, file_id='fixture-file-' + did,
                   file_name=did + '.json', sha256=bridge.sha(raw), size_bytes=len(raw))
        (self.evidence / (did + '.json')).write_bytes(raw)
        candidate = json.loads(self.cli('reserve', inputs=dict(registry=self.registry,
            packet=self.packet, delivered=OLD, manifest=raw, **{'manifest-ref': ref}), run=run))
        return raw, candidate, body

    def release(self, raw, candidate, write, ok=True):
        result = self.cli('release', inputs=dict(registry=self.registry, candidate=candidate,
            actual=self.store.value, manifest=raw, **{'write-result': write}),
            extra={'expected-version': 0, 'library-file-id': 'fixture-registry'}, ok=ok)
        if ok:
            self.outputs.append(result)
        return result

    def emitted(self):
        raw, candidate, body = self.prepare()
        response = self.release(raw, candidate, self.store.replace(candidate, 0))
        actual = dict(run_id='fixture-writer', created_at='2026-10-31T04:00:03Z',
            content_text=response.decode(), content_truncated=False, is_failure_message=False)
        return candidate, actual, body

    def overwritten(self):
        return dict(run_id='fixture-error', created_at='2026-10-31T04:05:00Z',
            content_text='EVIDENCE_READ_FAILED', content_truncated=False, is_failure_message=True)

    def test_unicode_exact_marker_success_ack_and_quiet_repeat(self):
        registry, actual, body = self.emitted()
        did, claim = next(iter(registry['claims'].items()))
        expected = (body + '\n\n' + bridge.PREFIX + did + ':' + claim['manifest_sha256'] + ':' + bridge.sha(body.encode())).encode()
        self.assertEqual(self.outputs, [expected])
        self.assertEqual(actual['content_text'].encode(), expected)
        packet = current_packet()
        packet['as_of'] = '2026-10-31T04:09:00Z'
        required = json.loads(self.cli('requirements', inputs=dict(registry=registry,
            packet=packet, delivered=OLD, **{'provider-result': actual}), now=NEXT, run='fixture-reader'))
        self.assertEqual(required['max_full_downloads'], 1)
        self.assertEqual(required['max_full_download_bytes'], claim['manifest_ref']['size_bytes'])
        self.assertEqual(required['manifests'][0], {'dispatch_id': did, **claim['manifest_ref']})
        first = self.plan(registry, actual)
        self.assertEqual(first['unknown_ids'], [])
        self.assertEqual(first['status'], 'SILENT')
        self.assertEqual(first['evidence_read_count'], 1)
        delivered = gate.compact(first['ack_receipt'])
        retry = self.plan(first['registry_candidate'], actual, delivered)
        self.assertIsNone(retry['ack_receipt'])
        self.assertFalse(retry['notify'])
        self.assertEqual(retry['evidence_read_count'], 0)
        self.assertEqual(len(self.outputs), 1)

    def test_ack_write_succeeded_but_response_lost_does_not_reack_or_resend(self):
        registry, actual, _ = self.emitted()
        first = self.plan(registry, actual)
        # Production must capture first; this versioned in-memory fixture is not
        # represented as a real Library/Notion write or a provider receipt.
        self.store.replace(first['registry_candidate'], 1)
        persisted_value = None
        try:
            persisted_value = gate.compact(first['ack_receipt'])
            raise TimeoutError('fixture: ack committed, response lost')
        except TimeoutError:
            pass
        retry = self.plan(self.store.value, self.overwritten(), persisted_value, n=4)
        self.assertIsNone(retry['ack_receipt'])
        self.assertEqual(retry['unknown_ids'], [])
        self.assertEqual(retry['item_ids'], current_packet(4)['acknowledgement_ids'][3:])
        self.assertEqual(retry['evidence_read_count'], 0)
        self.assertEqual(len(self.outputs), 1)

    def test_pointer_overwritten_after_durable_capture_recovers_exact_ack(self):
        registry, actual, _ = self.emitted()
        first = self.plan(registry, actual)
        self.store.replace(first['registry_candidate'], 1)
        retry = self.plan(self.store.value, self.overwritten(), n=4)
        self.assertEqual(retry['ack_receipt'], first['ack_receipt'])
        self.assertEqual(retry['unknown_ids'], [])
        self.assertEqual(retry['item_ids'], current_packet(4)['acknowledgement_ids'][3:])
        self.assertEqual(self.store.value['captures'][0]['result'], actual)
        self.assertEqual(len(self.outputs), 1)

    def test_pointer_overwritten_before_capture_stays_unknown_new_ids_continue(self):
        registry, _, _ = self.emitted()
        retry = self.plan(registry, self.overwritten(), n=4)
        self.assertIsNone(retry['ack_receipt'])
        self.assertEqual(set(retry['unknown_ids']), set(self.packet['acknowledgement_ids']))
        self.assertEqual(retry['item_ids'], current_packet(4)['acknowledgement_ids'][3:])
        self.assertEqual(retry['evidence_read_count'], 0)
        self.assertEqual(len(self.outputs), 1)

    def test_successful_output_with_temporarily_missing_result_never_releases_again(self):
        registry, actual, _ = self.emitted()
        missing = self.plan(registry)
        self.assertEqual(len(missing['unknown_ids']), 3)
        self.assertFalse(missing['notify'])
        self.assertIsNone(missing['ack_receipt'])
        found = self.plan(registry, actual)
        self.assertEqual(found['unknown_ids'], [])
        self.assertIsNotNone(found['ack_receipt'])
        self.assertEqual(len(self.outputs), 1)

    def test_concurrent_distinct_runs_one_winner_no_duplicate_on_retry(self):
        first = self.prepare('fixture-writer-a')
        second = self.prepare('fixture-writer-b')
        self.assertEqual(set(first[1]['claims']), set(second[1]['claims']))
        barrier, outcomes = threading.Barrier(2), []
        def compete(prepared):
            barrier.wait()
            try:
                result = self.store.replace(prepared[1], 0)
            except ValueError:
                result = {'status': 'CONFLICT'}
            outcomes.append((prepared, result))
        threads = [threading.Thread(target=compete, args=(p,)) for p in (first, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        for (raw, candidate, _), result in outcomes:
            self.release(raw, candidate, result, ok=result['status'] == 'succeeded')
        self.assertEqual(len(self.outputs), 1)
        again = self.plan(self.store.value)
        self.assertFalse(again['notify'])
        self.assertEqual(len(again['unknown_ids']), 3)
        raw = (first if first[1] == self.store.value else second)[0]
        claim = next(iter(self.store.value['claims'].values()))
        self.cli('reserve', inputs=dict(registry=self.store.value, packet=self.packet,
            delivered=OLD, manifest=raw, **{'manifest-ref': claim['manifest_ref']}), ok=False)
        self.assertEqual(len(self.outputs), 1)

    def test_before_write_failure_retry_and_lost_reservation_response(self):
        raw, candidate, _ = self.prepare()
        self.release(raw, candidate, {'status': 'failed'}, ok=False)
        self.assertEqual(self.outputs, [])
        self.assertEqual(len(self.plan(self.store.value)['item_ids']), 3)
        # Retry commits but loses its response: readback cannot replace the
        # missing direct success result, so this batch remains unknown.
        self.store.replace(candidate, 0)
        self.release(raw, candidate, {'status': 'unknown'}, ok=False)
        retry = self.plan(self.store.value)
        self.assertFalse(retry['notify'])
        self.assertEqual(len(retry['unknown_ids']), 3)
        self.assertEqual(self.outputs, [])

    def test_unicode_normalization_damage_and_partial_body_do_not_ack(self):
        import unicodedata
        registry, actual, _ = self.emitted()
        for body in [unicodedata.normalize('NFC', actual['content_text']),
                     actual['content_text'].replace('👩\u200d💻', '👩💻'),
                     actual['content_text'].split('\n\n', 1)[1]]:
            with self.subTest(damage=hashlib.sha256(body.encode()).hexdigest()):
                damaged = {**actual, 'content_text': body}
                decision = self.plan(registry, damaged, n=4)
                self.assertIsNone(decision['ack_receipt'])
                self.assertEqual(len(decision['unknown_ids']), 3)
                self.assertEqual(len(decision['item_ids']), 1)
        self.assertEqual(len(self.outputs), 1)


if __name__ == '__main__':
    unittest.main()
