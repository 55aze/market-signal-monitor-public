"""Regression for the SP:SPX 30m post-close timestamp of Nov 27, 2026."""
import unittest
from unittest.mock import Mock, patch

from test_freshness import Store

import pandas as pd

from market_signal_monitor.indicator import calculate
from market_signal_monitor.scanner import _exclude_spx_early_close_artifact, run

SPX = {"id": "SPX", "exchange": "SP", "symbol": "SPX", "extended_session": False}
EXTRA = pd.Timestamp("2026-11-27T18:30Z")
OPEN = pd.Timestamp("2026-11-27T14:30Z")
CLOSE = pd.Timestamp("2026-11-27T18:00Z")


def bars_for_session():
    index = pd.date_range(OPEN, EXTRA, freq="30min", name="time")
    bars = pd.DataFrame(dict(open=10., high=12., low=9., close=11., volume=1.), index=index)
    bars.loc[EXTRA, ["open", "high", "low", "close"]] = [99., 102., 98., 100.]
    return bars


class SPXEarlyCloseTests(unittest.TestCase):
    def setUp(self):
        # Use the official Thanksgiving Friday schedule as a fixture. The
        # scanner, timestamp validator and freshness engine all run unmocked.
        schedule = pd.DataFrame({"market_open": [OPEN], "market_close": [CLOSE]},
                                index=pd.DatetimeIndex(["2026-11-27"]))
        calendar = Mock()
        calendar.get_calendar.return_value.schedule.return_value = schedule
        self.enterContext(patch.dict("sys.modules", {"pandas_market_calendars": calendar}))
        self.config = {"pine_sha256": "abc", "warmup": 1, "timeframes": ["30m"],
                       "instruments": [SPX]}

    def test_scanner_excludes_only_extra_bar_before_calculation(self):
        bars = bars_for_session()
        with patch("market_signal_monitor.scanner.calculate", wraps=calculate) as calc:
            report = run(
                {"pine_sha256": "abc", "warmup": 1, "timeframes": ["30m"],
                 "instruments": [SPX]},
                since=OPEN.isoformat(), now=pd.Timestamp("2026-11-28T01:37Z"),
                fetcher=lambda *args: bars,
            )
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["streams"][0]["status"], "fetched_and_computed")
        self.assertEqual(report["streams"][0]["latest_processed_bar"], CLOSE.isoformat())
        self.assertEqual(report["streams"][0]["freshness"]["missing_count"], 0)
        self.assertIn("excluded_post_close_provider_bar",
                      [warning["kind"] for warning in report["warnings"]])
        calc.assert_called_once()
        pd.testing.assert_frame_equal(calc.call_args.args[0], bars.loc[:CLOSE])
        self.assertIn(EXTRA, bars.index)  # Existing raw response remains untouched.

    def test_exclusion_does_not_hide_a_real_gap(self):
        bars = bars_for_session().drop(pd.Timestamp("2026-11-27T17:30Z"))
        store = Store(OPEN)
        report = run(
            self.config, mode="live", since=OPEN.isoformat(), now=pd.Timestamp("2026-11-28T01:37Z"),
            fetcher=lambda *args: bars, client=Mock(), status_store=store,
        )
        self.assertEqual(report["streams"][0]["status"], "skipped_data_gap")
        self.assertEqual(store.successes, [])
        self.assertIn("2026-11-27T17:30:00+00:00", store.failures[0][2])

    def test_unrecognized_timestamp_still_fails_validation(self):
        bars = bars_for_session().rename(index={EXTRA: EXTRA + pd.Timedelta(minutes=30)})
        report = run(self.config, since=OPEN.isoformat(), now=pd.Timestamp("2026-11-28T01:37Z"),
                     fetcher=lambda *args: bars)
        self.assertEqual(report["errors"][0]["kind"], "bar_validation")

    def test_other_timestamps_feeds_timeframes_and_extended_data_unchanged(self):
        bars = bars_for_session()
        for instrument, timeframe, available in (
            (dict(SPX, exchange="TVC"), "30m", bars),
            (dict(SPX, id="SOX"), "30m", bars),
            (dict(SPX, extended_session=True), "30m", bars),
            (SPX, "4H", bars),
            (SPX, "30m", bars.shift(1, freq="D")),
        ):
            with self.subTest(instrument=instrument, timeframe=timeframe):
                clean, excluded = _exclude_spx_early_close_artifact(available, instrument, timeframe)
                self.assertIs(clean, available)
                self.assertIsNone(excluded)
