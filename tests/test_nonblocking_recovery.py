"""Regression tests for non-blocking gap handling; no provider or Notion writes."""
import unittest
from unittest.mock import Mock, patch
import pandas as pd
from market_signal_monitor.recovery import reconcile
from market_signal_monitor.scanner import run
from market_signal_monitor.backfill import StatusStore

BTC = dict(id="BTCUSD", exchange="BITSTAMP", symbol="BTCUSD",
           confirmation=dict(type="continuous_interval", id="btc-v1",
                             gap_schedule="continuous_24_7"))

def grid(n=8):
    return pd.date_range("2026-11-01T00:00Z", periods=n, freq="30min", name="time")

class RecoveryTests(unittest.TestCase):
    def test_old_two_bar_gap_does_not_block_latest_structure(self):
        t = grid()
        f, s = reconcile(t.delete([1,2]), BTC, "30m", t[-1]+pd.Timedelta(minutes=30), t[-1], t[0])
        self.assertEqual(f["status"], "current")
        self.assertEqual(f["structure_quality"], "provisional_history_gap")
        self.assertEqual(s["processed_through"], t[-1].isoformat())
        self.assertEqual(s["continuous_through"], t[0].isoformat())
        self.assertEqual(set(s["open_gaps"]), {t[1].isoformat(),t[2].isoformat()})
        self.assertEqual(f["signal_quality"], "withheld_pending_reconciliation")

    def test_repeated_scan_retains_gap_outside_rolling_window(self):
        t = grid(12)
        _, first = reconcile(t[:8].delete([1,2]), BTC, "30m", t[8], t[7], t[0])
        f, s = reconcile(t[6:], BTC, "30m", t[-1]+pd.Timedelta(minutes=30), t[-1],
                         t[0], first)
        self.assertEqual(s["processed_through"], t[-1].isoformat())
        self.assertEqual(set(s["open_gaps"]), set(first["open_gaps"]))
        self.assertEqual(s["open_gaps"][t[1].isoformat()]["first_seen"], first["open_gaps"][t[1].isoformat()]["first_seen"])
        self.assertEqual(s["continuous_through"], t[0].isoformat())
        self.assertTrue(f["historical_gap"])

    def test_reappearance_is_pending_replay_not_silent_resolution(self):
        t = grid(12)
        _, first = reconcile(t[:8].delete([1,2]), BTC, "30m", t[8], t[7], t[0])
        f,s = reconcile(t, BTC, "30m", t[-1]+pd.Timedelta(minutes=30), t[-1], t[0], first)
        self.assertEqual(s["open_gaps"], {})
        self.assertEqual(s["pending_replay"], [t[1].isoformat(), t[2].isoformat()])
        self.assertEqual(s["continuous_through"], t[0].isoformat())
        self.assertEqual(s["processed_through"], t[-1].isoformat())
        self.assertTrue(f["historical_gap"])

    def test_tail_arriving_next_scan_not_historical_replay(self):
        t = grid()
        f, s = reconcile(t[:5], BTC, "30m", t[6], t[4], t[0])
        self.assertEqual(f["status"], "stale_tail")
        self.assertFalse(f["historical_gap"])
        f, s = reconcile(t, BTC, "30m", t[-1]+pd.Timedelta(minutes=30), t[-1], t[4], s)
        self.assertEqual(f["status"], "current")
        self.assertFalse(f["historical_gap"])
        self.assertEqual(s["pending_replay"], [])
        self.assertEqual(s["continuous_through"], t[-1].isoformat())

    def test_full_ledger_not_truncated_to_report_limit(self):
        t = grid(30)
        f,s = reconcile(t.delete(list(range(1,21))), BTC, "30m",
                        t[-1]+pd.Timedelta(minutes=30), t[-1], t[0])
        self.assertEqual(len(s["open_gaps"]),20)
        self.assertEqual(len(f["missing_bar_opens"]),12)
        self.assertTrue(f["missing_truncated"])

    def test_checkpoint_outside_provider_window_does_not_block_structure(self):
        t = grid()
        f,s = reconcile(t[3:], BTC, "30m", t[-1]+pd.Timedelta(minutes=30), t[-1], t[0])
        self.assertTrue(s["history_unverified"])
        self.assertEqual(s["processed_through"], t[-1].isoformat())
        self.assertEqual(s["continuous_through"], t[0].isoformat())

    def test_regressed_provider_tail_rejected(self):
        t = grid()
        with self.assertRaisesRegex(ValueError,"older than committed"):
            reconcile(t[:5], BTC, "30m", t[6], t[4], t[0],
                      {"processed_through":t[-1].isoformat()})

    def test_status_write_keeps_gap_and_old_continuity(self):
        t = grid()
        f,s = reconcile(t.delete([1,2]), BTC, "30m", t[-1]+pd.Timedelta(minutes=30), t[-1], t[0])
        client = Mock()
        store = StatusStore(client,"test")
        store.freshness_fields = {"Expected Through","Freshness Status","Missing Count"}
        store.live_success("page", t[-1], t[-1], {"freshness":f, "recovery":s})
        props = client.request.call_args.args[2]["properties"]
        self.assertEqual(props["Continuous Through"]["date"]["start"],t[0].isoformat())
        self.assertEqual(props["Missing Count"]["number"],2)
        self.assertTrue(props["Unresolved Gap"]["rich_text"])

    def test_scanner_commits_structure_despite_old_gap(self):
        t = grid()
        bars = pd.DataFrame(dict(open=10.,high=12.,low=9.,close=11.),index=t.delete([1,2]))
        store, client = Mock(), Mock()
        store.load_live.return_value = ("page", t[0])
        store.load_recovery.return_value = {}
        cfg = dict(pine_sha256="abc",warmup=1,timeframes=["30m"],instruments=[BTC],
                   nonblocking_gap_recovery=True)
        # Pin the provider completion horizon to this fixture, not wall clock.
        actual = t[-1]+pd.Timedelta(minutes=30)
        with patch("market_signal_monitor.scanner.datetime") as dt:
            dt.now.return_value = actual.to_pydatetime()
            report = run(cfg,mode="live",since=t[0].isoformat(),now=actual,
                         fetcher=lambda *args:bars,client=client,status_store=store)
        self.assertEqual(report["errors"],[])
        self.assertEqual(report["streams"][0]["latest_processed_bar"],t[-1].isoformat())
        structure=store.live_success.call_args.kwargs["structure"]
        self.assertEqual(structure["recovery"]["continuous_through"],t[0].isoformat())
        self.assertEqual(structure["recovery"]["processed_through"],t[-1].isoformat())
        self.assertTrue(structure["freshness"]["historical_gap"])
        client.append.assert_not_called()
        store.live_failure.assert_not_called()

if __name__ == "__main__":
    unittest.main()
