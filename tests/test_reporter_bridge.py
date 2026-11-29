"""No live sends: compatibility bridge and optimistic storage fixtures."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import reporter_bridge as bridge
from test_reporter_delivery import current_packet, result_for, persisted, NOW

gate = bridge.gate
DEST, AUTO = 'fixture://signals', 'fixture-automation'
OLD = persisted([gate.identity('fixture', 'old')])
NEXT = '2026-10-31T04:10:00+00:00'


class CASStore:
    def __init__(self, value):
        self.value, self.version = deepcopy(value), 0
        self.lock = threading.Lock()

    def replace(self, value, expected):
        with self.lock:
            if self.version != expected:
                raise ValueError('version_conflict')
            self.value, self.version = deepcopy(value), self.version+1
            return {'status':'succeeded', 'operation':'replace_library_file',
                    'library_file_id':'fixture-registry', 'current_version_number':self.version}


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.baseline = dict(run_id='fixture-baseline', created_at='2026-10-31T01:00:00+00:00',
                             content_text='', content_truncated=False, is_failure_message=False)
        self.registry = bridge.initialize(AUTO, DEST, OLD, [], self.baseline,
                                          '2026-10-31T02:00:00+00:00', 'fixture-cutover')
        self.packet = current_packet()
        self.raws = {}

    def load(self, did, ref):
        if did not in self.raws:
            raise FileNotFoundError('fixture evidence unavailable')
        return self.raws[did]

    def plan(self, registry=None, result=None, packet=None, now=NOW, run='fixture-run-new'):
        return bridge.plan(packet or self.packet, OLD, registry or self.registry, result, self.load, now, run)

    def prepared(self, packet=None, registry=None):
        packet, registry = packet or self.packet, registry or self.registry
        d = self.plan(registry=registry, packet=packet)
        body = '新信号\n' + '\n'.join(i['line'] for i in d['report_items'])
        raw = bridge.prepare(packet, d, registry, body, d['item_ids'], NOW, 'fixture-run-new')
        m = gate.loads(raw.decode())
        ref = dict(library_file_id='fixture-evidence', file_id='fixture-pinned-file',
                   file_name='fixture.json', sha256=bridge.sha(raw), size_bytes=len(raw))
        self.raws[m['dispatch_id']] = raw
        return raw, ref

    def emitted(self):
        raw, ref = self.prepared()
        candidate = bridge.reserve(self.registry, self.packet, OLD, raw, ref, NOW)
        store = CASStore(self.registry)
        write = store.replace(candidate, 0)
        body = bridge.release(self.registry, candidate, store.value, write, 0, 'fixture-registry', raw)
        actual = dict(run_id='fixture-run-new', created_at='2026-10-31T04:00:03+00:00',
                      content_text=body, content_truncated=False, is_failure_message=False)
        return candidate, actual

    def next_packet(self, n=3):
        p = current_packet(n)
        p['as_of'] = '2026-10-31T04:09:00+00:00'
        return p

    def test_healthy_legacy_v3_provider_path_unchanged(self):
        actual = result_for()
        untouched = deepcopy(actual)
        decision = self.plan(result=actual)
        old_path = gate.plan(self.packet, OLD, NOW, latest_result=actual)
        self.assertEqual(decision['ack_receipt'], old_path['ack_receipt'])
        self.assertEqual(decision['report_items'], old_path['report_items'])
        self.assertEqual(actual, untouched)
        self.assertEqual(decision['registry_candidate']['captures'][0]['result'], actual)

    def test_healthy_new_marker_exact_provider_body_confirms_normally(self):
        registry, actual = self.emitted()
        result = self.plan(registry, actual, self.next_packet(), NEXT, 'fixture-next')
        self.assertEqual(result['status'], 'SILENT')
        self.assertEqual(result['unknown_ids'], [])
        self.assertEqual(set(result['ack_receipt']['item_ids']),
                         set(gate.persisted_receipt(OLD,NOW)['item_ids'] + self.packet['acknowledgement_ids']))
        self.assertNotIn(gate.MARKER, actual['content_text'])
        self.assertLess(len(actual['content_text'].split('\n\n')[-1]), 180)

    def test_captured_actual_result_survives_latest_error_overwrite(self):
        registry, actual = self.emitted()
        first = self.plan(registry, actual, self.next_packet(), NEXT, 'fixture-next')
        error = dict(run_id='fixture-error', created_at='2026-10-31T04:11:00+00:00',
                     content_text='EVIDENCE_READ_FAILED', content_truncated=False, is_failure_message=True)
        p = self.next_packet(4)
        recovered = self.plan(first['registry_candidate'], error, p, '2026-10-31T04:12:00+00:00', 'fixture-later')
        self.assertEqual(recovered['item_ids'], p['acknowledgement_ids'][3:])
        self.assertEqual(recovered['ack_receipt'], first['ack_receipt'])
        self.assertEqual(recovered['registry_candidate']['captures'][0]['result'], actual)

    def test_displaced_result_without_binding_keeps_unknown_but_new_proceeds(self):
        registry, _ = self.emitted()
        error = dict(run_id='fixture-error', created_at='2026-10-31T04:01:00+00:00',
                     content_text='EVIDENCE_READ_FAILED', content_truncated=False, is_failure_message=True)
        p = self.next_packet(4)
        result = self.plan(registry, error, p, NEXT, 'fixture-next')
        self.assertEqual(result['item_ids'], p['acknowledgement_ids'][3:])
        self.assertIsNone(result['ack_receipt'])
        self.assertEqual(set(result['unknown_ids']),set(self.packet['acknowledgement_ids']))

    def test_registered_body_corruption_or_partial_response_never_confirms(self):
        registry, actual = self.emitted()
        actual['content_text'] = actual['content_text'].replace('新信号','different',1)
        result = self.plan(registry, actual, self.next_packet(4), NEXT, 'fixture-next')
        self.assertIsNone(result['ack_receipt'])
        self.assertEqual(len(result['item_ids']),1)

    def test_registered_marker_corruption_or_loss_stays_unknown(self):
        for text in ['EVIDENCE_READ_FAILED', 'body\n\nSignalDispatch-v1: damaged']:
            registry, actual = self.emitted()
            actual['content_text'] = text
            result = self.plan(registry, actual, self.next_packet(4), NEXT, 'fixture-next')
            self.assertIsNone(result['ack_receipt'])
            self.assertEqual(len(result['item_ids']),1)

    def test_missing_or_corrupt_known_manifest_keeps_only_its_ids_unknown(self):
        registry, actual = self.emitted()
        for raw in [None,b'corrupted']:
            self.raws = {} if raw is None else {next(iter(registry['claims'])):raw}
            result = self.plan(registry, actual, self.next_packet(4), NEXT, 'fixture-next')
            self.assertIsNone(result['ack_receipt'])
            self.assertEqual(len(result['item_ids']),1)

    def test_wrong_run_or_current_retry_is_never_receipt(self):
        registry, actual = self.emitted()
        with self.assertRaises(gate.GateError):
            self.plan(registry, actual, self.next_packet(), NEXT, actual['run_id'])
        actual['run_id'] = 'unbound-room-message'
        with self.assertRaisesRegex(gate.GateError,'not bound'):
            self.plan(registry, actual, self.next_packet(), NEXT,'fixture-next')

    def test_source_read_truncation_missing_run_or_future_fails_closed(self):
        registry, actual = self.emitted()
        for change in [{'content_truncated':True},{'run_id':None},{'created_at':'2026-11-01T00:00:00Z'}]:
            bad=deepcopy(actual);bad.update(change)
            with self.assertRaises(gate.GateError):
                self.plan(registry,bad,self.next_packet(),NEXT,'fixture-next')

    def test_pre_cutover_unbounded_legacy_error_cannot_be_ignored(self):
        error=dict(run_id='old-unknown',created_at='2026-10-31T01:30:00Z',content_text='EVIDENCE_READ_FAILED',
                   content_truncated=False,is_failure_message=True)
        with self.assertRaises(gate.GateError):
            self.plan(result=error)

    def test_bare_legacy_receipt_stays_quarantined(self):
        actual=deepcopy(self.baseline)
        actual['created_at']='2026-10-31T03:00:00Z'
        actual['content_text']='Receipt: '+gate.compact(gate.make_receipt(self.packet['acknowledgement_ids']))
        result=self.plan(result=actual)
        self.assertEqual(result['status'],'SILENT')
        self.assertIsNone(result['ack_receipt'])
        self.assertEqual(len(result['quarantine_ids']),3)

    def test_parent_packet_validated_before_suppression(self):
        registry, actual=self.emitted()
        bad=self.next_packet();bad['report_items'][0]['line']='truncated'
        with self.assertRaises(gate.GateError):
            self.plan(registry,actual,bad,NEXT,'fixture-next')

    def test_registry_corruption_never_becomes_empty(self):
        registry,actual=self.emitted()
        result=self.plan(registry,actual,self.next_packet(),NEXT,'fixture-next')['registry_candidate']
        result['captures'][0]['result']['run_id']='altered'
        with self.assertRaisesRegex(gate.GateError,'stored provider result changed'):
            self.plan(result,None,self.next_packet(),NEXT,'fixture-next')

    def test_exact_library_hash_bytes_are_required(self):
        raw,ref=self.prepared();ref['sha256']='0'*64
        with self.assertRaises(gate.GateError):
            bridge.reserve(self.registry,self.packet,OLD,raw,ref,NOW)

    def test_cas_same_version_allows_only_one_competing_writer(self):
        raw,ref=self.prepared()
        a=bridge.reserve(self.registry,self.packet,OLD,raw,ref,NOW)
        store=CASStore(self.registry)
        success=[]
        def write():
            try:store.replace(a,0);success.append(True)
            except ValueError:success.append(False)
        threads=[threading.Thread(target=write) for _ in range(2)]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertEqual(sorted(success),[False,True])
        with self.assertRaisesRegex(gate.GateError,'already covered'):
            bridge.reserve(store.value,self.packet,OLD,raw,ref,NOW)

    def test_lost_cas_response_never_releases_even_if_reservation_exists(self):
        raw,ref=self.prepared();candidate=bridge.reserve(self.registry,self.packet,OLD,raw,ref,NOW)
        for response in [{},{'status':'unknown'},{'status':'succeeded','operation':'replace_library_file',
                        'library_file_id':'fixture-registry','current_version_number':2}]:
            with self.assertRaises(gate.GateError):
                bridge.release(self.registry,candidate,candidate,response,0,'fixture-registry',raw)

    def test_cas_readback_differs_no_release(self):
        raw,ref=self.prepared();candidate=bridge.reserve(self.registry,self.packet,OLD,raw,ref,NOW)
        write=CASStore(self.registry).replace(candidate,0)
        with self.assertRaises(gate.GateError):
            bridge.release(self.registry,candidate,self.registry,write,0,'fixture-registry',raw)

    def test_no_new_and_old_quarantine_stay_silent(self):
        registry=deepcopy(self.registry)
        registry['quarantine']=[gate.make_receipt(self.packet['acknowledgement_ids'])]
        result=self.plan(registry)
        self.assertEqual(result['status'],'SILENT');self.assertFalse(result['notify'])
        self.assertIsNone(result['ack_receipt'])

    def test_pre_send_ledger_change_prevents_release(self):
        raw,ref=self.prepared()
        with self.assertRaises(gate.GateError):
            bridge.reserve(self.registry,self.packet,persisted(self.packet['acknowledgement_ids']),raw,ref,NOW)

    def test_baseline_receipt_is_preserved_if_later_notion_write_loses_ids(self):
        missing = persisted([gate.identity('fixture','other')])
        result=bridge.plan(self.packet,missing,self.registry,None,self.load,NOW,'fixture-new')
        self.assertIn(gate.identity('fixture','old'),result['ack_receipt']['item_ids'])

    def test_release_cannot_remove_unrelated_quarantine(self):
        registry=deepcopy(self.registry)
        registry['quarantine']=[gate.make_receipt([gate.identity('fixture','isolated')])]
        raw,ref=self.prepared(registry=registry)
        candidate=bridge.reserve(registry,self.packet,OLD,raw,ref,NOW)
        candidate['quarantine']=[]
        write=CASStore(registry).replace(candidate,0)
        with self.assertRaisesRegex(gate.GateError,'unrelated registry state'):
            bridge.release(registry,candidate,candidate,write,0,'fixture-registry',raw)

    def test_resolved_history_zero_downloads_and_receipt_regression_reopens_only_missing(self):
        registry = deepcopy(self.registry)
        all_ids = gate.persisted_receipt(OLD, NOW)['item_ids'][:]
        for n in range(100):
            packet = current_packet(1, offset=n)
            decision = {'ack_receipt': None, 'item_ids': packet['acknowledgement_ids']}
            raw = bridge.prepare(packet, decision, registry, 'synthetic ' + str(n),
                                 decision['item_ids'], NOW, 'fixture-history-' + str(n))
            m = gate.loads(raw.decode())
            ref = dict(library_file_id='fixture-evidence-'+str(n), file_id='fixture-file-'+str(n),
                       file_name='fixture.json', sha256=bridge.sha(raw), size_bytes=len(raw))
            self.raws[m['dispatch_id']] = raw
            registry = bridge.reserve(registry, packet, OLD, raw, ref, NOW)
            actual = dict(run_id=m['run_id'], created_at='2026-10-31T04:00:03Z',
                          content_text=m['body']+'\n\n'+bridge.PREFIX+m['dispatch_id']+':'+bridge.sha(raw)+':'+m['body_sha256'],
                          content_truncated=False, is_failure_message=False)
            registry['captures'].append({'result':actual,'sha256':bridge.sha(bridge.encoded(actual))})
            all_ids.extend(m['item_ids'])
        # Cold invocation: no persistent cache is needed for already covered IDs.
        delivered = persisted(all_ids)
        required = bridge.required_evidence(self.next_packet(), delivered, registry, None, NEXT, 'fixture-next')
        self.assertEqual(required, dict(manifests=[], max_full_downloads=0, max_full_download_bytes=0))
        decision = bridge.plan(self.next_packet(), delivered, registry, None,
                               lambda *args: self.fail('resolved evidence reopened'), NEXT, 'fixture-next')
        self.assertEqual(decision['evidence_read_count'], 0)
        self.assertIsNone(decision['ack_receipt'])
        # Losing one persisted ID reopens exactly its immutable manifest; it is
        # never acknowledged based only on reservation state or a status flag.
        regressed = persisted(all_ids[:-1])
        required = bridge.required_evidence(self.next_packet(), regressed, registry, None, NEXT, 'fixture-next')
        self.assertEqual(required['max_full_downloads'], 1)
        restored = bridge.plan(self.next_packet(), regressed, registry, None, self.load, NEXT, 'fixture-next')
        self.assertEqual(restored['evidence_read_count'], 1)
        self.assertEqual(restored['ack_receipt']['item_ids'], all_ids)

    def test_required_evidence_unique_and_source_validation_not_bypassed_when_covered(self):
        registry, actual = self.emitted()
        first = self.plan(registry, actual, self.next_packet(), NEXT, 'fixture-next')
        registry = first['registry_candidate']
        variant = {**actual, 'fixture_metadata': 'different hash, same original body'}
        required = bridge.required_evidence(self.next_packet(), OLD, registry, variant, NEXT, 'fixture-next')
        self.assertEqual(required['max_full_downloads'], 1)
        calls = []
        def load(did, ref):
            calls.append(did)
            return self.load(did, ref)
        decision = bridge.plan(self.next_packet(), OLD, registry, variant, load, NEXT, 'fixture-next')
        self.assertEqual(len(calls), 1)
        self.assertEqual(decision['evidence_read_count'], 1)
        delivered = gate.compact(first['ack_receipt'])
        for bad in [{**actual, 'content_truncated':True}, {**actual, 'run_id':None}]:
            with self.assertRaises(gate.GateError):
                bridge.required_evidence(self.next_packet(), delivered, registry, bad, NEXT, 'fixture-next')
        with self.assertRaises(gate.GateError):
            bridge.required_evidence(self.next_packet(), delivered, registry, actual, NEXT, actual['run_id'])

    def test_cli_outputs_private_files_not_report_bytes_on_stdout(self):
        with tempfile.TemporaryDirectory() as directory:
            d=Path(directory)
            for name,value in [('packet',self.packet),('registry',self.registry)]:
                (d/name).write_text(json.dumps(value))
            (d/'delivered').write_text(OLD)
            out=d/'decision'
            r=subprocess.run([sys.executable,bridge.__file__,'plan','--packet',str(d/'packet'),
                '--registry',str(d/'registry'),'--delivered',str(d/'delivered'),'--now',NOW,
                '--run-id','fixture-run-new','--automation-id',AUTO,'--destination',DEST,'--out',str(out)],capture_output=True,text=True,check=True)
            self.assertNotIn('TEST000',r.stdout)
            self.assertEqual(json.loads(out.read_text())['status'],'READY')


if __name__=='__main__':
    unittest.main()
