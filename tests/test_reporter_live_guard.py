"""Synthetic reproduction of two old dividend events plus a new VIX event.

The actual producer and production CLI are used, with explicit fixture provider
reads and a versioned storage fixture. Nothing is sent and no live data is used.
"""
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import reporter_bridge as bridge
from market_signal_monitor.report_packet import packet as build_packet
from market_signal_monitor.state_engine import seed
from test_reporter_bridge import CASStore, OLD, NOW, NEXT, AUTO, DEST

gate = bridge.gate
ROOT = Path(__file__).resolve().parents[1]


def production_packet(include_new, at=NOW):
    states = [seed({'Ticker': ticker}) for ticker in ('DIVIDEND100', 'VIX_FIXTURE')]
    events = []
    for n, tf in enumerate(('30m', '4H', '4H')):
        ticker = 'DIVIDEND100' if n < 2 else 'VIX_FIXTURE'
        event = dict(id=gate.identity('synthetic-live-guard', n), kind='RAW_SIGNAL',
            ticker=ticker, origin_tf=tf, signal='Bottom' if n < 2 else 'Sell',
            price=100.0+n, value_unit='Price', at=f'2026-10-30T{10+n:02}:00:00+00:00',
            bar_at=f'2026-10-30T{6+n:02}:00:00+00:00',
            confirmed_at=f'2026-10-30T{10+n:02}:00:00+00:00', market_timezone='UTC')
        events.append(event)
        if n < 2 or include_new:
            states[0 if n < 2 else 1]['pending'].append(event)
    return build_packet(states, now=at, since='2026-10-28T00:00:00+00:00',
        membership={}, exposure={}, operational_errors=[], coverage='complete',
        signal_report=True, instruments=[{'id':s['ticker'], 'market_timezone':'UTC'} for s in states])


class LiveGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.evidence = self.root/'evidence'; self.evidence.mkdir()
        self.serial = 0
        self.q = [gate.make_receipt([gate.identity('synthetic-preserved-quarantine', n) for n in range(24)])]
        self.baseline = dict(run_id='fixture-baseline', created_at='2026-10-31T01:00:00Z',
            content_text='', content_truncated=False, is_failure_message=False)
        self.registry = bridge.initialize(AUTO, DEST, OLD, self.q, self.baseline,
            '2026-10-31T02:00:00Z', 'fixture-cutover')
        self.store = CASStore(self.registry)
        self.old_packet = production_packet(False)
        self.mixed_packet = production_packet(True, NEXT)
        self.old_ids = self.old_packet['acknowledgement_ids']
        self.new_id = self.mixed_packet['acknowledgement_ids'][-1]

    def envelope(self, result=None, current='fixture-next'):
        return {'automations':[{'id':AUTO, 'conversation_id':DEST, 'run_details':{
            'last_run':{'id':current,'started_at':'2026-10-31T04:09:00Z','recorded_status':'in_progress'},
            'latest_result':deepcopy(result)}}]}

    def registry_ref(self):
        raw=bridge.encoded(self.store.value)
        return dict(library_file_id='fixture-registry', file_id='fixture-current-file',
            file_name='registry.json', size_bytes=len(raw), sha256=bridge.sha(raw),
            current_version_number=self.store.version)

    def live(self, provider_read=None, *, delivered=OLD, packet=None, registry_raw=None,
             ref=None, current='fixture-next', command='live-plan', ok=True):
        self.serial += 1
        directory=self.root/str(self.serial);directory.mkdir()
        values={'packet':packet or self.mixed_packet,'delivered':delivered,
            'registry':registry_raw if registry_raw is not None else bridge.encoded(self.store.value),
            'registry-ref':ref or self.registry_ref(),
            'provider-read':provider_read if provider_read is not None else self.envelope(current=current)}
        args=[sys.executable,'-B',str(ROOT/'scripts/reporter_bridge.py'),command,
              '--automation-id',AUTO,'--destination',DEST,'--library-file-id','fixture-registry',
              '--now',NEXT,'--run-id',current,'--manifest-dir',str(self.evidence),'--out',str(directory/'out')]
        for name,value in values.items():
            raw=value if isinstance(value,bytes) else value.encode() if isinstance(value,str) else bridge.encoded(value)
            (directory/name).write_bytes(raw);args.extend(['--'+name,str(directory/name)])
        result=subprocess.run(args,capture_output=True,text=True)
        if not ok:
            self.assertEqual(result.returncode,2,result.stdout)
            self.assertFalse((directory/'out').exists())
            return json.loads(result.stderr)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertNotIn('DIVIDEND100',result.stdout)
        self.assertNotIn('VIX_FIXTURE',result.stdout)
        output=(directory/'out').read_bytes()
        self.assertEqual(json.loads(result.stdout)['sha256'],bridge.sha(output))
        return json.loads(output)

    def reserve_and_release(self, packet, decision, run_id, now):
        before=deepcopy(self.store.value)
        body='测试，不是真实交易信号\n'+'\n'.join(i['line'] for i in decision['report_items'])
        raw=bridge.prepare(packet,decision,before,body,decision['item_ids'],now,run_id)
        m=gate.loads(raw.decode())
        ref=dict(library_file_id='fixture-evidence-'+m['dispatch_id'],file_id='fixture-file-'+m['dispatch_id'],
            file_name=m['dispatch_id']+'.json',size_bytes=len(raw),sha256=bridge.sha(raw))
        (self.evidence/(m['dispatch_id']+'.json')).write_bytes(raw)
        candidate=bridge.reserve(before,packet,OLD,raw,ref,now)
        version=self.store.version
        write=self.store.replace(candidate,version)
        # Fixture CAS result is never represented as an actual provider/storage receipt.
        response=bridge.release(before,candidate,self.store.value,write,version,'fixture-registry',raw)
        return dict(run_id=run_id,created_at=(datetime.fromisoformat(now)+timedelta(seconds=3)).isoformat(),content_text=response,
            content_truncated=False,is_failure_message=False,chat_ref={'id':DEST,'type':'chatgpt'})

    def dispatched_old(self):
        decision=bridge.plan(self.old_packet,OLD,self.registry,None,None,NOW,'fixture-old-run')
        return self.reserve_and_release(self.old_packet,decision,'fixture-old-run',NOW)

    def test_reproduce_old_plan_resends_both_old_events_alongside_new(self):
        decision=gate.plan(self.mixed_packet,OLD,NEXT,latest_result=None,quarantine=self.q)
        self.assertEqual([i['id'] for i in decision['report_items']],self.old_ids+[self.new_id])
        self.assertIsNone(decision['ack_receipt'])
        self.assertEqual(decision['prior_kind'],'unavailable')

    def test_cold_durable_null_prior_suppresses_old_and_releases_only_new(self):
        self.dispatched_old()
        result=self.live()
        self.assertEqual(result['item_ids'],[self.new_id])
        self.assertEqual(set(result['unknown_ids']),set(self.old_ids))
        self.assertIsNone(result['ack_receipt'])
        self.assertEqual(result['registry_expected_version'],1)
        self.assertEqual(self.store.value['quarantine'],self.q)
        output=self.reserve_and_release(self.mixed_packet,result,'fixture-next',NEXT)['content_text']
        self.assertIn('VIX_FIXTURE',output)
        self.assertNotIn('DIVIDEND100',output)
        again=self.live(current='fixture-third')
        self.assertEqual(again['item_ids'],[])
        self.assertFalse(again['notify'])
        self.assertIsNone(again['ack_receipt'])
        self.assertEqual(set(again['unknown_ids']),set(self.old_ids+[self.new_id]))

    def test_actual_fixture_result_confirms_old_without_losing_new(self):
        actual=self.dispatched_old();untouched=deepcopy(actual)
        result=self.live(self.envelope(actual))
        self.assertEqual(actual,untouched)
        self.assertEqual(result['item_ids'],[self.new_id])
        self.assertEqual(set(result['ack_receipt']['item_ids'])-set(gate.loads(OLD)['item_ids']),set(self.old_ids))
        self.assertEqual(result['unknown_ids'],[])
        self.assertEqual(result['registry_candidate']['captures'][0]['result'],actual)
        self.store.replace(result['registry_candidate'],self.store.version)
        later=self.live(delivered=gate.compact(result['ack_receipt']))
        self.assertEqual(later['item_ids'],[self.new_id])
        self.assertIsNone(later['ack_receipt'])
        self.assertEqual(later['evidence_read_count'],0)
        self.assertEqual(self.store.value['quarantine'],self.q)

    def test_healthy_legacy_v3_result_remains_a_normal_ack_path(self):
        original=dict(run_id='fixture-legacy',created_at='2026-10-31T04:00:03Z',
            content_text='测试，不是真实交易信号\n'+gate.seal(self.old_packet,self.old_ids,NOW,quarantine=self.q),
            content_truncated=False,is_failure_message=False,chat_ref={'id':DEST,'type':'chatgpt'})
        expected=gate.plan(self.mixed_packet,OLD,NEXT,latest_result=original,quarantine=self.q)
        result=self.live(self.envelope(original))
        self.assertEqual(result['ack_receipt'],expected['ack_receipt'])
        self.assertEqual(result['report_items'],expected['report_items'])
        self.assertEqual(result['item_ids'],[self.new_id])

    def test_pointer_overwritten_before_capture_is_unknown_not_undelivered(self):
        self.dispatched_old()
        error=dict(run_id='fixture-error',created_at='2026-10-31T04:08:00Z',
            content_text='EVIDENCE_READ_FAILED',content_truncated=False,is_failure_message=True,
            chat_ref={'id':DEST,'type':'chatgpt'})
        result=self.live(self.envelope(error))
        self.assertEqual(result['item_ids'],[self.new_id])
        self.assertIsNone(result['ack_receipt'])
        self.assertEqual(set(result['unknown_ids']),set(self.old_ids))

    def test_captured_proof_survives_pointer_overwrite_and_lost_ack_response(self):
        actual=self.dispatched_old()
        first=self.live(self.envelope(actual))
        self.store.replace(first['registry_candidate'],self.store.version)
        after=self.live()  # original result now lives in durable captures
        self.assertEqual(after['ack_receipt'],first['ack_receipt'])
        self.assertEqual(after['item_ids'],[self.new_id])
        ack_committed_but_response_lost=gate.compact(first['ack_receipt'])
        retry=self.live(delivered=ack_committed_but_response_lost)
        self.assertEqual(retry['item_ids'],[self.new_id])
        self.assertIsNone(retry['ack_receipt'])

    def test_corrupt_partial_or_missing_manifest_never_marks_unknown_delivered(self):
        actual=self.dispatched_old()
        corrupt=deepcopy(actual);corrupt['content_text']=corrupt['content_text'].replace('DIVIDEND100','BROKEN',1)
        for evidence in (corrupt,{**actual,'content_text':'partial body only'}):
            result=self.live(self.envelope(evidence))
            self.assertEqual(result['item_ids'],[self.new_id]);self.assertIsNone(result['ack_receipt'])
        for path in self.evidence.iterdir():path.unlink()
        result=self.live(self.envelope(actual))
        self.assertEqual(result['item_ids'],[self.new_id]);self.assertIsNone(result['ack_receipt'])
        self.assertEqual(set(result['unknown_ids']),set(self.old_ids))

    def test_failed_or_ambiguous_native_read_cannot_be_defaulted_to_null(self):
        self.dispatched_old()
        for read in ({'status':'ERROR','message':'unavailable'}, {}, {'automations':[]},
                     {'automations':[{'id':AUTO,'run_details':{'last_run':{'id':'fixture-next'}}}]}):
            error=self.live(read,ok=False)
            self.assertEqual(error['status'],'SOURCE_READ_FAILED')
        for mutate in ('wrong-task','wrong-current','wrong-destination'):
            read=self.envelope()
            if mutate=='wrong-task':read['automations'][0]['id']='other'
            if mutate=='wrong-current':read['automations'][0]['run_details']['last_run']['id']='other'
            if mutate=='wrong-destination':read['automations'][0]['conversation_id']='other'
            self.assertEqual(self.live(read,ok=False)['status'],'SOURCE_READ_FAILED')

    def test_wrong_or_missing_durable_registry_never_falls_back_to_legacy(self):
        self.dispatched_old()
        for changes in ({'library_file_id':'wrong'}, {'current_version_number':None}, {'sha256':'0'*64}):
            ref={**self.registry_ref(),**changes}
            self.assertEqual(self.live(ref=ref,ok=False)['status'],'REGISTRY_READ_FAILED')
        self.live(registry_raw=b'{}',ok=False)

    def test_provider_binding_current_retry_and_truncation_fail_closed(self):
        actual=self.dispatched_old()
        for change in ({'run_id':'fixture-next'},{'content_truncated':True},
                       {'chat_ref':{'type':'chatgpt','id':'wrong'}},{'chat_ref':None}):
            self.assertEqual(self.live(self.envelope({**actual,**change}),ok=False)['status'],'SOURCE_READ_FAILED')

    def test_no_new_events_remains_quiet_and_unknowns_stay_unacknowledged(self):
        self.dispatched_old()
        p=production_packet(False,NEXT)
        result=self.live(packet=p)
        self.assertEqual(result['status'],'SILENT');self.assertFalse(result['notify'])
        self.assertEqual(set(result['unknown_ids']),set(self.old_ids));self.assertIsNone(result['ack_receipt'])

    def closed_read(self):
        read=self.envelope()
        read['automations'][0]['run_details']['last_run'].update(
            id='fixture-closed-legacy',started_at='2026-10-31T03:00:00Z',recorded_status='no_update')
        return read

    def test_null_bootstrap_uses_accounted_snapshot_not_fabricated_prior(self):
        delivered=gate.compact({**gate.make_receipt(gate.loads(OLD)['item_ids']+self.old_ids),
            'delivered_at':None,'delivery_evidence':'prior_complete_report'})
        registry=bridge.initialize_accounted(AUTO,DEST,self.old_packet,delivered,self.q,self.closed_read(),NOW)
        self.assertIsNone(registry['baseline_result'])
        self.assertEqual(registry['quarantine'],self.q)
        self.assertEqual(registry['accounted_baseline']['value']['provider_read'],self.closed_read())
        bridge.validate_registry(registry)
        self.store=CASStore(registry)
        result=self.live(delivered=delivered)
        self.assertEqual(result['item_ids'],[self.new_id]);self.assertIsNone(result['ack_receipt'])

    def test_accounted_bootstrap_preserves_unknown_as_quarantine_never_ack(self):
        quarantine=self.q+[gate.make_receipt(self.old_ids)]
        registry=bridge.initialize_accounted(AUTO,DEST,self.old_packet,OLD,quarantine,self.closed_read(),NOW)
        self.assertEqual(registry['baseline_receipt'],gate.loads(OLD))
        self.store=CASStore(registry)
        result=self.live()
        self.assertEqual(result['item_ids'],[self.new_id]);self.assertIsNone(result['ack_receipt'])
        self.assertTrue(set(self.old_ids)<=set(result['quarantine_ids']))

    def test_null_bootstrap_rejects_unaccounted_or_bounded_outbox(self):
        with self.assertRaisesRegex(gate.GateError,'unaccounted'):
            bridge.initialize_accounted(AUTO,DEST,self.old_packet,OLD,self.q,self.closed_read(),NOW)
        bounded=deepcopy(self.old_packet)
        bounded['batch']['remaining']=1;bounded['batch']['total_pending']+=1
        with self.assertRaisesRegex(gate.GateError,'bounded outbox'):
            bridge.initialize_accounted(AUTO,DEST,bounded,OLD,self.q+[gate.make_receipt(self.old_ids)],self.closed_read(),NOW)

    def test_null_bootstrap_requires_successful_scoped_closed_source_and_retains_baseline(self):
        q=self.q+[gate.make_receipt(self.old_ids)]
        for changed in ('running','wrong-destination','missing-result'):
            read=self.closed_read()
            if changed=='running':read['automations'][0]['run_details']['last_run']['recorded_status']='in_progress'
            if changed=='wrong-destination':read['automations'][0]['conversation_id']='other'
            if changed=='missing-result':del read['automations'][0]['run_details']['latest_result']
            with self.assertRaises(gate.GateError):
                bridge.initialize_accounted(AUTO,DEST,self.old_packet,OLD,q,read,NOW)
        registry=bridge.initialize_accounted(AUTO,DEST,self.old_packet,OLD,q,self.closed_read(),NOW)
        registry['quarantine']=self.q
        with self.assertRaisesRegex(gate.GateError,'cannot be removed'):
            bridge.validate_registry(registry)
        registry['quarantine']=q;registry['accounted_baseline']['value']['packet']['batch']['remaining']=1
        with self.assertRaisesRegex(gate.GateError,'snapshot missing/changed'):
            bridge.validate_registry(registry)

    def test_accounted_bootstrap_cli_saves_real_null_without_fake_result(self):
        d=self.root/'bootstrap';d.mkdir()
        for name,value in [('packet',self.old_packet),('quarantine',self.q+[gate.make_receipt(self.old_ids)]),
                           ('provider-read',self.closed_read())]:
            (d/name).write_text(gate.compact(value))
        (d/'delivered').write_text(OLD)
        args=[sys.executable,'-B',str(ROOT/'scripts/reporter_bridge.py'),'init-accounted',
            '--automation-id',AUTO,'--destination',DEST,'--packet',str(d/'packet'),
            '--quarantine',str(d/'quarantine'),'--provider-read',str(d/'provider-read'),
            '--delivered',str(d/'delivered'),'--now',NOW,'--out',str(d/'registry')]
        run=subprocess.run(args,capture_output=True,text=True,check=True)
        registry=gate.loads((d/'registry').read_text());bridge.validate_registry(registry)
        self.assertIsNone(registry['baseline_result'])
        self.assertEqual(registry['baseline_receipt'],gate.loads(OLD))
        self.assertNotIn('DIVIDEND100',run.stdout)

    def test_live_requirements_cold_read_is_bounded(self):
        actual=self.dispatched_old()
        result=self.live(self.envelope(actual),command='live-requirements')
        self.assertEqual(result['max_full_downloads'],1)
        self.assertEqual(result['registry_expected_version'],1)
        self.assertEqual(result['registry_library_file_id'],'fixture-registry')


if __name__=='__main__':
    unittest.main()
