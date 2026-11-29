import unittest
from unittest.mock import patch
import numpy as np
import pandas as pd
from market_signal_monitor.recovery_signals import stable_masks, recovery_events, suffix_evidence
from market_signal_monitor.indicator import calculate
from test_nonblocking_recovery import BTC

def series(n=800):
    t=pd.date_range("2026-11-01T00:00Z",periods=n,freq="30min",name="time")
    x=np.arange(n)
    c=100+4*np.sin(x/13)+2*np.sin(x/5)+0.01*x
    return pd.DataFrame(dict(open=c,high=c+1,low=c-1,close=c),index=t)

class RecoverySignalTests(unittest.TestCase):
    def test_contiguous_suffix_starts_after_last_expected_hole(self):
        b=series(100).drop(series(100).index[[10,30]])
        s=suffix_evidence(b,BTC,"30m",b.index[-1]+pd.Timedelta(minutes=30),b.index[-1])
        self.assertEqual(s.index[0],series(100).index[31])

    def test_independent_seed_agreement_recovers_signal_readiness(self):
        b=series()
        first,second=calculate(b),calculate(b.iloc[26:])
        masks=stable_masks(first,second)
        self.assertTrue(masks.iloc[-1].all())
        self.assertFalse(masks.iloc[0].any())
        second.loc[second.index[-1],"DXDX"]=1-first.loc[second.index[-1],"DXDX"]
        self.assertFalse(stable_masks(first,second).iloc[-1]["DXDX"])

    def test_historical_discoveries_and_live_ids_remain_distinct(self):
        b=series()
        now=b.index[-1]+pd.Timedelta(minutes=30)
        old={"event_id":"old","timestamp":b.index[-2].isoformat()}
        new={"event_id":"new","timestamp":b.index[-1].isoformat()}
        with patch("market_signal_monitor.recovery_signals.extract_events",side_effect=lambda *a,**k:[dict(old),dict(new)]):
            state={}
            events,_=recovery_events(b,BTC,"30m",now,b.index[-1],"v",b.index[0].isoformat(),{},state)
            self.assertTrue(all(e["backfill"] for e in events))
            prev={"processed_through":b.index[-2].isoformat()}
            state={}
            events,_=recovery_events(b,BTC,"30m",now,b.index[-1],"v",b.index[0].isoformat(),prev,state)
            self.assertTrue(events[0]["backfill"])
            self.assertFalse(events[1]["backfill"])
            self.assertEqual(state["live_event_ids"],["new"])
            prev={"processed_through":b.index[-1].isoformat(),**state}
            events,_=recovery_events(b,BTC,"30m",now,b.index[-1],"v",b.index[0].isoformat(),prev,{})
            self.assertFalse(events[1]["backfill"])

if __name__=="__main__": unittest.main()
