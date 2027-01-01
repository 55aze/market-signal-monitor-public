"""UTC timestamp replay with no provider or delivery clients."""
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

import pandas as pd

from market_signal_monitor.calendar_exceptions import calendar_exclusion
from market_signal_monitor.confirmation import confirmation_times
from market_signal_monitor.freshness import assess_freshness, scan_due
from market_signal_monitor.scanner import run

GOLD = dict(id="XAUUSD", exchange="OANDA", symbol="XAUUSD", extended_session=False)
BRENT = dict(id="BRENT", exchange="ICEEUR", symbol="BRN1!")
VIX = dict(id="VIX", exchange="CBOE", symbol="VIX")
NOW = pd.Timestamp("2027-01-01T02:47:23Z")


def replay(inst, tf, ix):
    data = pd.DataFrame(dict(open=2., high=3., low=1., close=2., volume=10.), index=ix)
    store = Mock()
    store.load_live.return_value = ("isolated", ix[0])
    with patch("market_signal_monitor.scanner.datetime", wraps=datetime) as clock:
        clock.now.return_value = NOW.to_pydatetime()
        report = run(dict(pine_sha256="fixture", instruments=[inst], timeframes=[tf],
                          warmup=0, schedule_by_close=True),
                     mode="live", since="2026-12-01T00:00Z", now=NOW,
                     fetcher=lambda *_: data, client=Mock(), status_store=store)
    return report["streams"][0]


class WinterTests(unittest.TestCase):
    def test_gold_replay(self):
        for tf, start, step in [("4H", "2026-12-24T18:00Z", "4h"),
                                ("1D", "2026-12-23T22:00Z", "1D")]:
            with self.subTest(tf=tf):
                ix = pd.DatetimeIndex([pd.Timestamp(start), *pd.date_range(
                    "2026-12-27T22:00Z", "2026-12-31T18:00Z", freq=step)])
                stream = replay(GOLD, tf, ix)
                self.assertEqual(stream["status"], "fetched_and_computed", stream)
                self.assertEqual(stream["freshness"]["status"], "current")
                self.assertEqual(stream["freshness"]["expected_latest"], ix[-1].isoformat())
                self.assertEqual(replay(GOLD, tf, ix.delete(1))["status"], "skipped_data_gap")

    def test_brent_week(self):
        ix = pd.to_datetime(["2026-12-20T23:00Z", "2026-12-27T23:00Z"])
        stream = replay(BRENT, "1W", ix)
        self.assertEqual(stream["status"], "fetched_and_computed", stream)
        self.assertEqual(confirmation_times(pd.DataFrame(index=ix), BRENT, "1W")[-1],
                         pd.Timestamp("2026-12-31T20:00Z"))
        self.assertFalse(scan_due(BRENT, "1W", ix[0], "2026-12-31T19:59Z"))
        self.assertTrue(scan_due(BRENT, "1W", ix[0], "2026-12-31T20:00Z"))


    def test_reopen_requires_first_bar(self):
        for inst, previous, label, close in [
            (GOLD, "2026-12-30T22:00Z", "2027-01-03T22:00Z", "2027-01-04T22:00Z"),
            (BRENT, "2026-12-31T00:00Z", "2027-01-03T23:00Z", "2027-01-04T23:00Z"),
            (VIX, "2026-12-31T08:15Z", "2027-01-04T08:15Z", "2027-01-04T21:16Z"),
        ]:
            with self.subTest(inst=inst):
                cp, op, end = map(pd.Timestamp, (previous, label, close))
                self.assertFalse(scan_due(inst, "1D", cp, end - pd.Timedelta(seconds=1)))
                self.assertTrue(scan_due(inst, "1D", cp, end))
                self.assertEqual(assess_freshness([cp], inst, "1D", end, cp, cp)["missing_bar_opens"],
                                 [op.isoformat()])
                self.assertEqual(assess_freshness([cp, op], inst, "1D", end, op, cp)["status"], "current")
                self.assertEqual(confirmation_times(pd.DataFrame(index=[op]), inst, "1D"), [end])

    def test_recheck_only_expired_audits(self):
        from market_signal_monitor.calendar_exceptions import needs_calendar_recheck
        old = dict(status="unverifiable", verification="audit_calendar_expired_or_out_of_scope")
        self.assertTrue(needs_calendar_recheck(BRENT, "1D", old))
        self.assertFalse(needs_calendar_recheck(BRENT, "1D", dict(status="current")))
        self.assertFalse(needs_calendar_recheck(GOLD, "1D", old))

    def test_unknown_anchors_and_out_of_scope(self):
        for inst, bad in [(BRENT, "2028-01-03T01:00Z"), (BRENT, "2027-01-04T01:00Z"),
                          (VIX, "2027-01-01T08:15Z"), (VIX, "2027-01-04T08:00Z")]:
            with self.assertRaises(ValueError):
                confirmation_times(pd.DataFrame(index=pd.to_datetime([bad])), inst, "1D")
        self.assertIsNone(calendar_exclusion(GOLD, "4H", "2027-12-24T22:00Z"))

    def test_ledger_preserves_genuine_and_unknown_gaps(self):
        from market_signal_monitor.recovery import reconcile
        cp = pd.Timestamp("2026-12-31T21:30Z")
        real = pd.Timestamp("2026-12-24T18:30Z")
        closed = pd.Timestamp("2026-12-24T19:00Z")
        observed = pd.Timestamp("2026-12-25T03:00Z")
        old = {x.isoformat(): dict(reason="expected_native_bar_missing") for x in [real, closed]}
        old[observed.isoformat()] = dict(reason="previously_observed_native_bar_missing")
        _, state = reconcile(pd.DatetimeIndex([cp]), GOLD, "30m", NOW, cp, cp,
                             dict(open_gaps=old, processed_through=cp.isoformat()))
        self.assertEqual(set(state["open_gaps"]), {real.isoformat(), observed.isoformat()})
        self.assertEqual(set(state["calendar_excluded_gaps"]), {closed.isoformat()})
        for inst in [dict(GOLD, extended_session=True), dict(GOLD, exchange="FX_IDC"), BRENT]:
            self.assertIsNone(calendar_exclusion(inst, "30m", closed))
        for label in ["2026-12-27T23:00Z", "2026-12-31T21:30Z", "2027-01-03T23:00Z"]:
            self.assertIsNone(calendar_exclusion(GOLD, "30m", label))
