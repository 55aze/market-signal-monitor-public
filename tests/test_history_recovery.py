"""Regression tests for historical correction and independent live delivery."""
import unittest
from unittest.mock import Mock,patch
import pandas as pd
from market_signal_monitor.recovery import reconcile
from market_signal_monitor.recovery_revisions import fingerprints,pack_fingerprints,unpack_fingerprints,encode_recovery,decode_recovery
from market_signal_monitor.recovery_fetch import deep_fetch_request,deeper_fetch
from market_signal_monitor.history_reconcile import revised_payload,revision_summaries,replay_plan,finish_replay,queue_historical,historical_written
from market_signal_monitor.notion import Notion,event_properties,rich
from market_signal_monitor.scanner import run
from market_signal_monitor.state_engine import seed,acknowledge
from market_signal_monitor.state_pipeline import process_ticker
from market_signal_monitor.report_packet import packet
from test_recovery_signals import series
from test_nonblocking_recovery import BTC

def event(eid,at,signal="Bottom",price=100.,backfill=False):
    at=pd.Timestamp(at)
    return dict(event_id=eid,ticker="BTCUSD",provider="tvDatafeed_nologin",
        exchange="BITSTAMP",symbol="BTCUSD",session="regular",adjustment="splits",
        timeframe="30m",indicator_version="v",timestamp=at.isoformat(),
        signal=signal,price=price,first_seen=(at+pd.Timedelta(hours=1)).isoformat(),
        confirmation_at=(at+pd.Timedelta(minutes=30)).isoformat(),
        market_timezone="UTC",value_unit="Price",backfill=backfill)

class MemoryNotion(Notion):
    """Exercise the actual reconciliation method without any external writes."""
    def __init__(self):
        self.events_source="memory"
        self.rows={}
        self.patches=[]
    def preflight(self): pass
    def query(self,source,filters):
        if "and" in filters:
            start=pd.Timestamp(filters["and"][-2]["date"]["on_or_after"])
            end=pd.Timestamp(filters["and"][-1]["date"]["on_or_before"])
            return iter([r for r in self.rows.values()
                if start<=pd.Timestamp(r["properties"]["Timestamp"]["date"]["start"])<=end])
        return iter([])
    def request(self,method,path,body=None):
        assert method=="PATCH"
        eid=path.split("/")[-1]
        self.patches.append(body["properties"])
        self.rows[eid]["properties"].update(body["properties"])
    def append(self,e):
        eid=e["event_id"]
        if eid in self.rows: return False
        self.rows[eid]=dict(id=eid,properties=event_properties(e,"ticker"))
        return True

class HistoricalRecoveryTests(unittest.TestCase):
    def test_native_revision_detection_regresses_only_continuity(self):
        b=series(30)
        t=b.index
        _,old=reconcile(t,BTC,"30m",t[-1]+pd.Timedelta(minutes=30),t[-1],t[0],bars=b)
        new=series(31).drop(t[8]).copy()
        new.loc[t[10],"high"]+=1
        f,r=reconcile(new.index,BTC,"30m",new.index[-1]+pd.Timedelta(minutes=30),new.index[-1],
            t[-1],old,bars=new)
        self.assertEqual(r["processed_through"],new.index[-1].isoformat())
        self.assertEqual(r["continuous_through"],t[7].isoformat())
        self.assertIn(t[8].isoformat(),r["open_gaps"])
        self.assertIn(t[10].isoformat(),r["pending_replay"])
        self.assertTrue(f["historical_gap"])

    def test_fingerprints_and_large_state_roundtrip(self):
        b=series(100)
        h=fingerprints(b,b.index[-1])
        self.assertEqual(unpack_fingerprints(pack_fingerprints(h)),h)
        state={"open_gaps":{"a":{"detail":"x"*140000}},"pending_replay":["a"]}
        encoded=encode_recovery(state)
        self.assertEqual(encoded["encoding"],"json+zlib+base64-v1")
        self.assertEqual(decode_recovery(encoded),state)

    def test_failed_deep_retry_preserves_primary_response(self):
        b=series(80)
        now=b.index[-1]+pd.Timedelta(minutes=30)
        prior={"open_gaps":{b.index[0].isoformat():{}}}
        primary=b.iloc[-20:]
        attempt=deep_fetch_request(prior,primary,BTC,"30m",now,20,max_bars=100)
        self.assertTrue(20<attempt["requested_bars"]<=100)
        def fail(*args): raise RuntimeError("offline")
        result,receipt=deeper_fetch(fail,primary,BTC,"30m",now,attempt)
        self.assertIs(result,primary)
        self.assertEqual(receipt["result"],"failed")
        prior["deep_attempt"]=receipt
        self.assertIsNone(deep_fetch_request(prior,primary,BTC,"30m",now,20))

    def test_replay_plan_uses_repaired_actual_segment(self):
        b=series()
        now=b.index[-1]+pd.Timedelta(minutes=30)
        p,reason=replay_plan(b,BTC,"30m",now,b.index[-1],"v",
            {"processed_through":b.index[-1].isoformat()},
            {"pending_replay":[b.index[-5].isoformat()]})
        self.assertEqual(reason,"ready")
        self.assertTrue(p["complete"])
        self.assertEqual(len(p["eligible"]),5)

    def test_revision_idempotent_and_reactivation_preserves_provenance(self):
        t=series(10).index
        a=event("a",t[2])
        b=event("a",t[2],price=101.,backfill=True)
        new=revised_payload(a,b,t[-1].isoformat())
        self.assertFalse(new["backfill"])
        self.assertEqual(new["first_seen"],a["first_seen"])
        self.assertIsNone(revised_payload(new,b,t[-1].isoformat()))
        invalid=revised_payload(new,None,t[-1].isoformat())
        self.assertEqual(invalid["_reconciliation"]["state"],"invalidated")
        self.assertIsNone(revised_payload(invalid,None,t[-1].isoformat()))
        self.assertIsNone(revision_summaries(invalid)[-1]["price"])
        active=revised_payload(invalid,b,t[-1].isoformat())
        self.assertEqual(len(active["_reconciliation"]["history"]),3)

    def test_notion_reconciles_existing_new_and_invalidated_without_receipt_mutation(self):
        t=series(10).index
        db=MemoryNotion()
        old=event("old",t[1])
        removed=event("removed",t[2],"Sell")
        unready=event("unready",t[3])
        for e in (old,removed,unready): db.append(e)
        db.rows["old"]["properties"]["Report Status"]={"select":{"name":"Reported"}}
        db.rows["old"]["properties"]["Surfaced"]={"checkbox":True}
        revised=event("old",t[1],price=101.,backfill=True)
        discovered=event("new",t[4],backfill=True)
        plan=dict(start=t[1].isoformat(),end=t[4].isoformat(),complete=False,
                  unready_decisions=1,eligible={t[1].isoformat():["Bottom"],t[2].isoformat():["Sell"],
                  t[3].isoformat():[],t[4].isoformat():["Bottom"]},events=[revised,discovered])
        first=db.reconcile_history(plan,BTC,"30m","v",t[-1].isoformat())
        self.assertEqual(first["counts"],{"revised":1,"invalidated":1,"reactivated":0,"discovered":1})
        self.assertEqual(db.rows["old"]["properties"]["Report Status"]["select"]["name"],"Reported")
        self.assertEqual(db.rows["removed"]["properties"]["Validation"]["select"]["name"],"Invalidated")
        self.assertEqual(db.rows["unready"]["properties"]["Validation"]["select"]["name"],"Unvalidated")
        self.assertEqual(db.rows["new"]["properties"]["Report Status"]["select"]["name"],"Historical - Silent")
        for props in db.patches:
            self.assertFalse({"Report Status","Surfaced","First Seen","Backfill","Event ID"} & props.keys())
        second=db.reconcile_history(plan,BTC,"30m","v",t[-1].isoformat())
        self.assertEqual(sum(second["counts"].values()),0)
        self.assertEqual({r["revision_id"] for r in first["journal"]},{r["revision_id"] for r in second["journal"]})

    def test_repair_failure_does_not_undo_live_commit(self):
        b=series(100)
        now=b.index[-1]+pd.Timedelta(minutes=30)
        store,client=Mock(),Mock()
        trace=[]
        store.load_live.return_value=("page",b.index[-5])
        store.load_recovery.return_value={"processed_through":b.index[-2].isoformat(),
                                         "pending_replay":[b.index[-4].isoformat()]}
        store.live_success.side_effect=lambda *a,**k:trace.append("live_commit")
        def fail(*a,**k):
            trace.append("history_retry")
            raise RuntimeError("historical write unavailable")
        client.reconcile_history.side_effect=fail
        config=dict(pine_sha256="abc",warmup=1,timeframes=["30m"],instruments=[BTC],
                    nonblocking_gap_recovery=True,nonblocking_history_replay=True)
        with patch("market_signal_monitor.scanner.datetime") as dt,patch(
                "market_signal_monitor.scanner.replay_plan",return_value=({"complete":True},"ready")):
            dt.now.return_value=now.to_pydatetime()
            report=run(config,mode="live",since=b.index[0].isoformat(),now=now,
                       fetcher=lambda *args:b,client=client,status_store=store)
        self.assertEqual(trace,["live_commit","history_retry"])
        self.assertEqual(report["errors"],[])
        self.assertTrue(any(w["kind"]=="historical_replay_pending" for w in report["warnings"]))
        store.live_failure.assert_not_called()

    def test_correction_outbox_idempotent_and_legacy_packet_compatible(self):
        t=series(10).index
        old=event("old",t[1])
        invalid=revised_payload(old,None,t[-1].isoformat())
        revisions=revision_summaries(invalid,reported=True)
        state=seed({"Ticker":"BTCUSD"},activated_at=t[0].isoformat())
        state["lineage"]=[dict(event_id="old",timeframe="30m",signal="Bottom",
            timestamp=old["timestamp"],confirmation_at=old["confirmation_at"])]
        batch={"30m":{"historical_revisions":revisions}}
        state=process_ticker(state,batch,[],t[-1].isoformat())
        self.assertFalse(state["lineage"])
        self.assertEqual(len(state["pending"]),1)
        kwargs=dict(now=t[-1].isoformat(),since=t[0].isoformat(),signal_report=True)
        self.assertEqual(packet([state],**kwargs)["report_items"],[])
        new=packet([state],include_corrections=True,**kwargs)
        self.assertEqual(new["report_items"][0]["kind"],"HISTORICAL_CORRECTION")
        self.assertEqual(new["acknowledgement_ids"],[state["pending"][0]["id"]])
        state=acknowledge(state,new["acknowledgement_ids"],confirmed_at=t[-1].isoformat())
        state=process_ticker(state,batch,[],t[-1].isoformat())
        self.assertFalse(state["pending"])
        self.assertEqual(len(state["delivered"]),1)

if __name__=="__main__": unittest.main()
