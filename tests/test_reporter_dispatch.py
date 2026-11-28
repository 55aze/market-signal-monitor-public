"""Synthetic fixture transport only. No test sends to the production conversation."""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import reporter_dispatch as dispatch
import reporter_dispatch_notion as notion
from test_reporter_delivery import current_packet, persisted, NOW
gate = dispatch.gate

DEST = 'fixture://isolated-signals'
OLD = persisted([gate.identity('synthetic', 'already-reported')])


def render(items):
    return '\n'.join(i['line'] for i in items), [i['id'] for i in items]


class FixtureTransport:
    """Provider-owned store; send and query derive receipts from stored messages.

    This implements a trusted query for testing. It is deliberately NOT an
    implementation of ChatGPT's final-response transport.
    """
    provider = 'isolated-sqlite-fixture'

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute('CREATE TABLE IF NOT EXISTS messages (attempt TEXT PRIMARY KEY, receipt TEXT)')
        self.db.commit()
        self.calls, self.mode, self.read_mode = 0, 'deliver', 'normal'

    def preflight(self, manifest):
        if self.mode == 'preflight_failure':
            raise OSError('fixture unavailable before send')

    def observation(self, manifest, attempt, outcome='delivered'):
        return dict(provider=self.provider, source='send_response', source_ref='fixture-event/' + attempt['attempt_id'],
                    destination=manifest['destination'], dispatch_id=manifest['dispatch_id'],
                    attempt_id=attempt['attempt_id'], run_id=attempt['run_id'],
                    payload_sha256=manifest['payload_sha256'], observed_at=NOW, outcome=outcome,
                    message_id='fixture-message/' + attempt['attempt_id'], delivered_at=NOW,
                    content_text=manifest['body'], item_ids=manifest['item_ids'] if outcome == 'delivered' else [])

    def send(self, manifest, attempt):
        self.calls += 1
        if self.mode == 'fail_before_send':
            return self.observation(manifest, attempt, 'not_sent')
        if self.mode == 'unproven_exception':
            raise OSError('no authoritative receipt')
        obs = self.observation(manifest, attempt)
        if self.mode == 'partial':
            obs['item_ids'] = obs['item_ids'][:1]
        with self.db:
            self.db.execute('INSERT INTO messages VALUES (?,?)', (attempt['attempt_id'], json.dumps(obs)))
        if self.mode == 'lost_response':
            raise TimeoutError('message committed; response lost')
        if self.mode == 'corrupt_response':
            obs['content_text'] += 'corrupt'
        return obs

    def lookup(self, manifest, attempt):
        if self.read_mode == 'unsupported':
            return None
        row = self.db.execute('SELECT receipt FROM messages WHERE attempt=?', (attempt['attempt_id'],)).fetchone()
        if not row:
            return None  # absence is unknown, never not_sent
        obs = json.loads(row[0])
        obs['source'] = 'provider_query'
        if self.read_mode == 'wrong_run':
            obs['run_id'] = 'another-run'
        elif self.read_mode == 'wrong_destination':
            obs['destination'] = 'fixture://wrong'
        elif self.read_mode == 'corrupt':
            obs['content_text'] += 'corrupt'
        return obs


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.journal = dispatch.SQLiteJournal(self.path / 'journal.db')
        self.reporter = dispatch.Dispatcher(self.journal, DEST, clock=lambda: NOW)
        self.transport = FixtureTransport(self.path / 'messages.db')
        self.packet = current_packet()

    def prepare(self, packet=None):
        return self.reporter.prepare(packet or self.packet, OLD, [], NOW, render=render)

    def send(self, did):
        return self.reporter.send(did, self.transport, NOW, run_id='fixture-run-1', packet=self.packet, delivered=OLD, quarantine=[])

    def test_stable_id_ignores_batch_time_run_and_context(self):
        first = self.prepare()
        modified = deepcopy(self.packet)
        modified['as_of'] = NOW
        modified['watch_context'] = {'rows': []}
        self.assertEqual(first['dispatch_id'], dispatch.dispatch_id(DEST, modified['acknowledgement_ids']))
        self.assertNotEqual(first['dispatch_id'], dispatch.dispatch_id('fixture://other', modified['acknowledgement_ids']))
        repeated = self.prepare(modified)
        self.assertEqual(repeated['retryable_dispatch_ids'], [first['dispatch_id']])
        self.assertFalse(repeated['notify'])
        self.assertEqual(len(self.journal.records()), 1)

    def test_delivery_receipt_and_cold_recovery_ignore_latest_error(self):
        did = self.prepare()['dispatch_id']
        self.assertEqual(self.send(did), 'delivered')
        # Replace an unrelated latest result with an error. No API reads it.
        (self.path / 'latest.json').write_text('{"content_text":"EVIDENCE_READ_FAILED"}')
        cold = dispatch.SQLiteJournal(self.path / 'journal.db')
        planned = dispatch.plan(self.packet, OLD, [], cold.records(), DEST, NOW)
        self.assertEqual(set(planned['ack_receipt']['item_ids']),
                         set(self.packet['acknowledgement_ids'] + gate.persisted_receipt(OLD, NOW)['item_ids']))
        self.assertEqual(planned['status'], 'SILENT')
        observation = cold.records()[-1]['value']['observation']
        self.assertEqual(observation['run_id'], 'fixture-run-1')
        self.assertTrue(observation['message_id'].startswith('fixture-message/'))

    def test_success_response_lost_query_recovers_without_resend(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode = 'lost_response'
        self.assertEqual(self.send(did), 'unknown')
        self.assertEqual(self.send(did), 'unknown')
        self.assertEqual(self.transport.calls, 1)
        self.assertEqual(self.reporter.reconcile(did, self.transport, NOW), 'delivered')
        self.assertEqual(self.transport.calls, 1)

    def test_unknown_transport_without_query_never_resends_or_acknowledges(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode, self.transport.read_mode = 'lost_response', 'unsupported'
        self.assertEqual(self.send(did), 'unknown')
        for _ in range(3):
            self.assertEqual(self.reporter.reconcile(did, self.transport, NOW), 'unknown')
            self.assertEqual(self.send(did), 'unknown')
        planned = self.prepare()
        self.assertIsNone(planned['ack_receipt'])
        self.assertEqual(planned['status'], 'DELIVERY_UNKNOWN')
        self.assertFalse(planned['notify'])
        self.assertEqual(self.transport.calls, 1)

    def test_preflight_failure_is_known_not_sent_and_retryable(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode = 'preflight_failure'
        with self.assertRaises(OSError):
            self.send(did)
        self.assertEqual(self.reporter.states(NOW)[did]['status'], 'not_sent')
        self.assertEqual(len(self.journal.records()), 1)
        self.transport.mode = 'deliver'
        self.assertEqual(self.send(did), 'delivered')

    def test_authoritative_not_sent_allows_retry_same_dispatch_new_attempt(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode = 'fail_before_send'
        self.assertEqual(self.send(did), 'not_sent')
        first = self.reporter.states(NOW)[did]['attempt']['attempt_id']
        self.transport.mode = 'deliver'
        self.assertEqual(self.send(did), 'delivered')
        self.assertNotEqual(self.reporter.states(NOW)[did]['attempt']['attempt_id'], first)

    def test_generic_exception_and_empty_lookup_do_not_mean_not_sent(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode = 'unproven_exception'
        self.assertEqual(self.send(did), 'unknown')
        self.assertEqual(self.reporter.reconcile(did, self.transport, NOW), 'unknown')
        self.assertEqual(self.send(did), 'unknown')
        self.assertEqual(self.transport.calls, 1)

    def test_corrupt_response_requires_valid_provider_readback(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode = 'corrupt_response'
        self.assertEqual(self.send(did), 'unknown')
        self.transport.read_mode = 'corrupt'
        self.assertEqual(self.reporter.reconcile(did, self.transport, NOW), 'unknown')
        self.transport.read_mode = 'normal'
        self.assertEqual(self.reporter.reconcile(did, self.transport, NOW), 'delivered')

    def test_unbound_message_cannot_be_promoted_to_receipt(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode = 'lost_response'
        self.send(did)
        for bad in ['wrong_run', 'wrong_destination']:
            self.transport.read_mode = bad
            self.assertEqual(self.reporter.reconcile(did, self.transport, NOW), 'unknown')
        self.assertIsNone(self.prepare()['ack_receipt'])

    def test_duplicate_run_and_partial_overlap_do_not_resend(self):
        did = self.prepare()['dispatch_id']
        self.send(did)
        self.assertEqual(self.send(did), 'delivered')
        bigger = current_packet(5)
        planned = self.prepare(bigger)
        self.assertEqual(planned['item_ids'], bigger['acknowledgement_ids'][3:])
        self.assertEqual(self.transport.calls, 1)

    def test_partial_delivery_only_acknowledges_proven_subset(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode = 'partial'
        self.assertEqual(self.send(did), 'partial')
        planned = self.prepare()
        self.assertEqual(set(planned['ack_receipt']['item_ids']) - set(gate.persisted_receipt(OLD, NOW)['item_ids']),
                         set(self.packet['acknowledgement_ids'][:1]))
        self.assertEqual(set(planned['unknown_ids']), set(self.packet['acknowledgement_ids'][1:]))
        self.assertEqual(self.send(did), 'partial')
        self.assertEqual(self.transport.calls, 1)

    def test_no_new_signals_is_silent_and_does_not_render_or_write(self):
        result = self.reporter.prepare(self.packet, persisted(self.packet['acknowledgement_ids']), [], NOW,
                                       render=lambda _: self.fail('must not render'))
        self.assertEqual(result['status'], 'SILENT')
        self.assertFalse(result['notify'])
        self.assertEqual(self.journal.records(), [])
        self.assertEqual(self.transport.calls, 0)

    def test_historical_quarantine_stays_independent_and_never_acked(self):
        q = [gate.make_receipt(self.packet['acknowledgement_ids'])]
        result = self.reporter.prepare(self.packet, OLD, q, NOW, render=lambda _: self.fail('must not render'))
        self.assertEqual(result['status'], 'SILENT')
        self.assertIsNone(result['ack_receipt'])
        self.assertEqual(set(result['quarantine_ids']), set(self.packet['acknowledgement_ids']))
        self.assertEqual(self.journal.records(), [])

    def test_journal_corruption_or_missing_record_fails_closed(self):
        did = self.prepare()['dispatch_id']
        self.send(did)
        records = self.journal.records()
        for altered in [records[1:], records + records[:1], [deepcopy(r) for r in records]]:
            if len(altered) == len(records):
                altered[0]['value']['body'] += 'corrupt'
            with self.assertRaises(gate.GateError):
                dispatch.plan(self.packet, OLD, [], altered, DEST, NOW)

    def test_changed_pending_content_is_not_silently_suppressed(self):
        self.prepare()
        changed = deepcopy(self.packet)
        changed['report_items'][0]['market_timezone'] = 'UTC'
        with self.assertRaisesRegex(gate.GateError, 'pending event changed'):
            self.prepare(changed)

    def test_prepare_write_response_lost_does_not_send(self):
        original = self.journal.append
        def lost(value):
            original(value)
            raise TimeoutError('persisted but response lost')
        self.journal.append = lost
        with self.assertRaises(TimeoutError):
            self.prepare()
        self.journal.append = original
        retried = self.prepare()
        self.assertEqual(len(retried['retryable_dispatch_ids']), 1)
        self.assertEqual(self.transport.calls, 0)

    def test_attempt_write_response_lost_stays_unknown_without_send(self):
        did = self.prepare()['dispatch_id']
        original = self.journal.append
        def lost(value):
            original(value)
            raise TimeoutError('attempt persisted but response lost')
        self.journal.append = lost
        with self.assertRaises(TimeoutError):
            self.send(did)
        self.journal.append = original
        self.assertEqual(self.send(did), 'unknown')
        self.assertEqual(self.transport.calls, 0)

    def test_atomic_append_conflict_prevents_second_sender(self):
        did = self.prepare()['dispatch_id']
        state = self.reporter.states(NOW)[did]
        value = dict(version=dispatch.VERSION, dispatch_id=did, sequence=1,
                     previous=state['chain'][-1]['sha256'], kind='attempt', at=NOW,
                     attempt_id=gate.identity('attempt', did, 1), run_id='fixture-run-1')
        self.journal.append(value)
        with self.assertRaisesRegex(gate.GateError, 'JOURNAL_CONFLICT'):
            dispatch.SQLiteJournal(self.path / 'journal.db').append(value)
        self.assertEqual(self.send(did), 'unknown')
        self.assertEqual(self.transport.calls, 0)

    def test_legacy_body_compression_rejected_and_renderer_omission_rejected(self):
        for rendering in [(gate.MARKER + 'payload', self.packet['acknowledgement_ids']), ('body', [])]:
            with self.assertRaises(gate.GateError):
                self.reporter.prepare(self.packet, OLD, [], NOW, render=lambda _: rendering)
        self.assertEqual(self.journal.records(), [])

    def test_retry_rechecks_current_outbox_receipt_and_quarantine(self):
        did = self.prepare()['dispatch_id']
        for packet, delivered, quarantine in [
            (self.packet, persisted(self.packet['acknowledgement_ids']), []),
            (self.packet, OLD, [gate.make_receipt(self.packet['acknowledgement_ids'])]),
            (current_packet(0), OLD, []),
        ]:
            with self.assertRaises(gate.GateError):
                self.reporter.send(did, self.transport, NOW, run_id='fixture-run-1',
                                   packet=packet, delivered=delivered, quarantine=quarantine)
        self.assertEqual(self.transport.calls, 0)
        self.assertEqual(len(self.journal.records()), 1)

    def test_concurrent_different_batch_cannot_reserve_same_event(self):
        self.prepare()
        other = deepcopy(self.journal.records()[0]['value'])
        other['item_ids'] = other['rendered_ids'] = other['item_ids'][:1]
        other['dispatch_id'] = dispatch.dispatch_id(DEST, other['item_ids'])
        with self.assertRaisesRegex(gate.GateError, 'multiple dispatches'):
            dispatch.SQLiteJournal(self.path / 'journal.db').append(other)
        self.assertEqual(len(self.journal.records()), 1)

    def test_final_response_handoff_is_unknown_and_never_reemitted(self):
        did = self.prepare()['dispatch_id']
        handoff = self.reporter.handoff_final_response(did, NOW, run_id='fixture-run-1', packet=self.packet, delivered=OLD, quarantine=[])
        self.assertEqual(handoff['body'], render(self.packet['report_items'])[0])
        self.assertEqual(handoff['status'], 'unknown')
        cold = dispatch.Dispatcher(dispatch.SQLiteJournal(self.path / 'journal.db'), DEST)
        self.assertIsNone(cold.handoff_final_response(did, NOW, run_id='fixture-run-2', packet=self.packet, delivered=OLD, quarantine=[])['body'])
        self.assertIsNone(self.prepare()['ack_receipt'])
        # Unknown old dispatch does not suppress unrelated new events.
        self.assertEqual(self.prepare(current_packet(4))['item_ids'], current_packet(4)['acknowledgement_ids'][3:])
        self.assertEqual(self.transport.calls, 0)

    def test_send_latency_uses_completion_clock_not_attempt_start(self):
        did = self.prepare()['dispatch_id']
        later = '2026-10-31T04:00:05+00:00'
        self.reporter.clock = lambda: later
        send = self.transport.send
        def delayed(manifest, attempt):
            obs = send(manifest, attempt)
            obs['observed_at'] = obs['delivered_at'] = later
            return obs
        self.transport.send = delayed
        self.assertEqual(self.send(did), 'delivered')
        self.assertEqual(self.reporter.states(later)[did]['chain'][-1]['value']['at'], later)

    def test_production_adapter_fails_before_send(self):
        did = self.prepare()['dispatch_id']
        with self.assertRaisesRegex(gate.GateError, 'TRANSPORT_UNAVAILABLE'):
            self.reporter.send(did, dispatch.ChatGPTFinalResponseTransport(), NOW, run_id='test', packet=self.packet, delivered=OLD, quarantine=[])
        self.assertEqual(self.reporter.states(NOW)[did]['status'], 'not_sent')

    def test_cli_cold_process_uses_persisted_records_not_latest(self):
        did = self.prepare()['dispatch_id']
        self.transport.mode = 'lost_response'
        self.send(did)
        inputs = {'packet': self.packet, 'quarantine': [], 'journal': self.journal.records()}
        for name, value in inputs.items():
            (self.path / name).write_text(json.dumps(value))
        (self.path / 'delivered').write_text(OLD)
        args = [sys.executable, str(Path(dispatch.__file__)), '--destination', DEST, '--now', NOW]
        for name in ['packet', 'quarantine', 'journal', 'delivered']:
            args += ['--' + name, str(self.path / name)]
        result = subprocess.run(args, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout)['status'], 'DELIVERY_UNKNOWN')


class NotionFixture:
    def __init__(self):
        self.rows, self.writes, self.mode = [], [], 'normal'

    def query(self, source, filters):
        yield from deepcopy(self.rows)

    def request(self, method, path, body=None):
        if method == 'GET' and path.startswith('data_sources/'):
            return {'properties': {n: {'type': t} for n, t in
                                   [('Name', 'title'), ('Packet', 'rich_text'), ('Delivered IDs', 'rich_text')]}}
        if method == 'POST':
            self.writes.append((method, path, deepcopy(body)))
            row = {'id': 'fixture-row-' + str(len(self.rows)), **deepcopy(body)}
            self.rows.append(row)
            if self.mode == 'lost_response':
                raise TimeoutError('created; response lost')
            return row
        if method == 'GET':
            return next(deepcopy(r) for r in self.rows if path == 'pages/' + r['id'])
        raise AssertionError('must not PATCH production state')


class NotionJournalTests(unittest.TestCase):
    def setUp(self):
        self.client = NotionFixture()
        self.journal = notion.NotionJournal(self.client, 'fixture-existing-reports', writer_guard=threading.Lock())
        self.reporter = dispatch.Dispatcher(self.journal, DEST, clock=lambda: NOW)

    def prepare(self):
        return self.reporter.prepare(current_packet(), OLD, [], NOW, render=render)

    def test_existing_schema_immutable_rows_and_readback(self):
        self.prepare()
        self.assertEqual(len(self.journal.records()), 1)
        method, path, body = self.client.writes[0]
        self.assertEqual((method, path), ('POST', 'pages'))
        self.assertEqual(set(body['properties']), {'Name', 'Packet', 'Delivered IDs'})
        self.assertEqual(body['properties']['Delivered IDs'], {'rich_text': []})
        self.assertEqual(self.prepare()['status'], 'SILENT')
        self.assertEqual(len(self.client.writes), 1)

    def test_no_external_single_writer_guard_no_write(self):
        self.journal.guard = None
        with self.assertRaisesRegex(gate.GateError, 'single-writer'):
            self.prepare()
        self.assertEqual(self.client.writes, [])

    def test_ambiguous_create_recovered_by_full_query_without_retry(self):
        self.client.mode = 'lost_response'
        with self.assertRaises(TimeoutError):
            self.prepare()
        self.client.mode = 'normal'
        self.assertEqual(len(self.prepare()['retryable_dispatch_ids']), 1)
        self.assertEqual(len(self.client.writes), 1)

    def test_duplicate_or_damaged_record_is_not_silently_ignored(self):
        self.prepare()
        self.client.rows += deepcopy(self.client.rows)
        with self.assertRaisesRegex(gate.GateError, 'duplicate journal key'):
            self.prepare()


if __name__ == '__main__':
    unittest.main()
