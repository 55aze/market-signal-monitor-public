"""Regression cases for documented holiday exclusions and actual missing FX bars."""
import unittest
from unittest.mock import Mock
from datetime import datetime as RealDateTime, timezone
from unittest.mock import patch

import pandas as pd
from market_signal_monitor.freshness import assess_freshness, scan_due
from market_signal_monitor.recovery import reconcile

DXY = {"id": "DXY", "exchange": "TVC", "symbol": "DXY", "extended_session": False}
JPY = {"id": "JPYUSD", "exchange": "FX_IDC", "symbol": "JPYUSD", "extended_session": False}
NOW = pd.Timestamp("2026-12-26T04:46:00Z")


def t(s):
    return pd.Timestamp(s)


def entry(reason="expected_native_bar_missing"):
    return {"first_seen": "2026-12-26T00:00:00+00:00", "reason": reason, "attempts": 2}


class HolidayRegression(unittest.TestCase):
    def test_dxy_30m_christmas_tail_not_a_gap(self):
        last = t("2026-12-24T23:00:00Z")
        v = assess_freshness(pd.DatetimeIndex([last]), DXY, "30m", NOW, last,
                             previous_through=last, include_all=True)
        self.assertEqual((v["status"], v["missing_count"]), ("current", 0))
        self.assertEqual(v["expected_latest"], last.isoformat())

    def test_dxy_4h_and_daily_christmas_tail_not_a_gap(self):
        for tf, at in [("4H", "2026-12-24T20:00:00Z"), ("1D", "2026-12-24T00:00:00Z")]:
            with self.subTest(tf=tf):
                last = t(at)
                v = assess_freshness(pd.DatetimeIndex([last]), DXY, tf, NOW, last,
                                     previous_through=last)
                self.assertEqual((v["status"], v["missing_count"]), ("current", 0))
                self.assertFalse(scan_due(DXY, tf, last, NOW))

    def test_old_ledger_reclassifies_only_documented_expected_opens(self):
        holiday = pd.date_range("2026-12-25T00:30Z", "2026-12-25T21:30Z", freq="30min")
        old = [t("2026-12-22T11:00Z"), t("2026-12-22T11:30Z")]
        checkpoint, actual = t("2026-12-22T10:30Z"), t("2026-12-24T23:00Z")
        previous = {"processed_through": actual.isoformat(),
                    "open_gaps": {at.isoformat(): entry() for at in [*holiday, *old]},
                    "pending_replay": [], "history_unverified": False}
        index = pd.DatetimeIndex([checkpoint, actual])
        coverage, state = reconcile(index, DXY, "30m", NOW, actual, checkpoint, previous)
        self.assertEqual(len(holiday), 43)
        self.assertEqual(set(state["open_gaps"]), {at.isoformat() for at in old})
        self.assertEqual(len(state["calendar_excluded_gaps"]), 43)
        self.assertEqual(state["resolved_gaps"], {})
        self.assertEqual(state["pending_replay"], [])
        self.assertEqual(coverage["missing_count"], 2)
        self.assertTrue(coverage["historical_gap"])
        self.assertEqual(state["continuous_through"], checkpoint.isoformat())
        c2, s2 = reconcile(index, DXY, "30m", NOW, actual, checkpoint, state)
        self.assertEqual(s2["calendar_excluded_gaps"], state["calendar_excluded_gaps"])
        self.assertEqual(c2["missing_count"], 2)

    def test_observed_disappearance_is_not_reclassified(self):
        at = t("2026-12-25T10:30Z")
        checkpoint = t("2026-12-24T23:00Z")
        p = {"processed_through": checkpoint.isoformat(),
             "open_gaps": {at.isoformat(): entry("previously_observed_native_bar_missing")}}
        c, s = reconcile(pd.DatetimeIndex([checkpoint]), DXY, "30m",
                         NOW, checkpoint, checkpoint, p)
        self.assertIn(at.isoformat(), s["open_gaps"])
        self.assertEqual(s["calendar_excluded_gaps"], {})

    def test_normal_session_and_reopen_holes_are_detected(self):
        last = t("2026-12-24T12:00Z")
        v = assess_freshness(pd.DatetimeIndex([last]), DXY, "30m",
                             t("2026-12-24T13:30Z"), last, previous_through=last)
        self.assertGreater(v["missing_count"], 0)
        last = t("2026-12-24T23:00Z")
        v = assess_freshness(pd.DatetimeIndex([last]), DXY, "30m",
                             t("2026-12-28T03:00Z"), last, previous_through=last)
        self.assertGreater(v["missing_count"], 0)
        self.assertTrue(all(x.startswith(("2026-12-27","2026-12-28")) for x in v["missing_bar_opens"]))

    def test_dxy_next_documented_holiday(self):
        last = t("2026-12-31T23:00Z")
        v = assess_freshness(pd.DatetimeIndex([last]), DXY, "30m",
                             t("2027-01-02T04:46Z"), last, previous_through=last)
        self.assertEqual((v["status"], v["missing_count"]), ("current", 0))

    def test_jpyusd_gaps_preserved_and_progress_independent(self):
        for tf, stamps, expected in [
            ("30m", ["2026-12-25T10:00Z","2026-12-25T21:00Z","2026-12-25T21:30Z"], 21),
            ("4H", ["2026-12-25T10:00Z","2026-12-25T18:00Z"], 1),
        ]:
            with self.subTest(tf=tf):
                idx = pd.DatetimeIndex(stamps)
                c, s = reconcile(idx, JPY, tf, NOW, idx[-1], idx[0], {})
                self.assertEqual(c["missing_count"], expected)
                self.assertEqual(c["status"], "current")
                self.assertTrue(c["historical_gap"])
                self.assertEqual(s["processed_through"], idx[-1].isoformat())
                self.assertEqual(s["continuous_through"], idx[0].isoformat())
                self.assertEqual(c["structure_quality"], "provisional_history_gap")
                self.assertEqual(c["signal_quality"], "withheld_pending_reconciliation")

    def test_higher_tf_recheck_is_scoped(self):
        from market_signal_monitor.calendar_exceptions import needs_calendar_recheck
        prev = {"status":"stale_tail","expected_latest":"2026-12-25T20:00:00Z",
                "missing_bar_opens":["2026-12-25T04:00:00Z"]}
        self.assertTrue(needs_calendar_recheck(DXY, "4H", prev))
        self.assertFalse(needs_calendar_recheck(JPY, "4H", prev))
        self.assertFalse(needs_calendar_recheck(DXY, "4H", {**prev,"status":"current"}))
        self.assertFalse(needs_calendar_recheck(DXY, "1W", prev))

    def test_rollout_scope(self):
        from market_signal_monitor.recovery import recovery_enabled_for
        config = {"instruments":[DXY,JPY], "nonblocking_gap_recovery":True,
                  "nonblocking_gap_recovery_instruments":["DXY","JPYUSD"],
                  "nonblocking_gap_recovery_streams":["JPYUSD:4H"]}
        for tf in ("30m","4H"):
            self.assertTrue(recovery_enabled_for(config, JPY, tf))
        self.assertTrue(recovery_enabled_for(config, DXY, "30m"))
        self.assertFalse(recovery_enabled_for(config, DXY, "4H"))
        self.assertFalse(recovery_enabled_for(config, JPY, "1D"))
        self.assertFalse(recovery_enabled_for({**config,"nonblocking_gap_recovery":False}, JPY, "4H"))

    def test_jpyusd_scanner_commits_provisional_4h_without_live_signal(self):
        from market_signal_monitor.scanner import run
        idx = pd.DatetimeIndex(["2026-12-25T10:00Z","2026-12-25T18:00Z"], name="time")
        bars = pd.DataFrame({"open":[1.,1.],"high":[1.1,1.1],
                             "low":[.9,.9],"close":[1.,1.]}, index=idx)
        config = {"instruments":[JPY],"timeframes":["4H"],"warmup":0,
                  "pine_sha256":"abc","nonblocking_gap_recovery":True,
                  "nonblocking_gap_recovery_instruments":["JPYUSD"],
                  "nonblocking_gap_recovery_streams":["JPYUSD:4H"],
                  "nonblocking_signal_recovery":True}
        client, store = Mock(), Mock()
        store.load_live.return_value = ("JPYUSD:4H", idx[0])
        store.load_recovery.return_value = {}
        store.load_last_freshness.return_value = {}
        class Clock(RealDateTime):
            @classmethod
            def now(cls, tz=None):
                return NOW.to_pydatetime()
        def calculated(frame):
            result = frame.copy()
            for n in ("D","A","M","ema20","ema50","ema100","ema200",
                      "blueUpperBand","blueLowerBand","yellowUpperBand","yellowLowerBand"):
                result[n] = 1.0
            result["DXDX"] = 0
            result["DBJGXC"] = 0
            return result
        with patch("market_signal_monitor.scanner.datetime", Clock), \
             patch("market_signal_monitor.scanner.calculate", side_effect=calculated):
            report = run(config,mode="live",since=idx[0].isoformat(),
                         fetcher=lambda *args: bars, client=client, status_store=store)
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["events"]), 0)
        self.assertEqual(report["streams"][0]["status"], "fetched_and_computed")
        self.assertEqual(store.live_success.call_count, 1)
        structure = store.live_success.call_args.kwargs["structure"]
        self.assertEqual(structure["recovery"]["processed_through"], idx[-1].isoformat())
        self.assertEqual(structure["recovery"]["continuous_through"], idx[0].isoformat())
        self.assertEqual(structure["freshness"]["missing_count"], 1)
        client.append.assert_not_called()
        store.live_failure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
