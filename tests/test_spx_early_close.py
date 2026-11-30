"""Regression for the SP:SPX 30m/4H post-close timestamp of Nov 27, 2026."""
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
NEXT_OPEN = pd.Timestamp("2026-11-30T14:30Z")
NEXT_AFTERNOON = pd.Timestamp("2026-11-30T18:30Z")
NEXT_CLOSE = pd.Timestamp("2026-11-30T21:00Z")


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
        cases = [(SPX, timeframe, bars) for timeframe in ("1H", "1D", "1W")]
        for timeframe in ("30m", "4H"):
            cases.extend((instrument, timeframe, bars) for instrument in (
                dict(SPX, exchange="TVC"), dict(SPX, id="SOX"),
                dict(SPX, symbol="OTHER"), dict(SPX, extended_session=True),
            ))
            cases.append((SPX, timeframe, bars.shift(1, freq="D")))
        for instrument, timeframe, available in cases:
            with self.subTest(instrument=instrument, timeframe=timeframe):
                clean, excluded = _exclude_spx_early_close_artifact(available, instrument, timeframe)
                self.assertIs(clean, available)
                self.assertIsNone(excluded)


class SPXFourHourEarlyCloseTests(unittest.TestCase):
    def setUp(self):
        schedule = pd.DataFrame(
            {"market_open": [OPEN, NEXT_OPEN], "market_close": [CLOSE, NEXT_CLOSE]},
            index=pd.DatetimeIndex(["2026-11-27", "2026-11-30"]),
        )
        calendar = Mock()
        calendar.get_calendar.return_value.schedule.return_value = schedule
        self.enterContext(patch.dict("sys.modules", {"pandas_market_calendars": calendar}))
        self.now = pd.Timestamp("2026-11-30T21:37Z")
        clock = self.enterContext(patch("market_signal_monitor.scanner.datetime"))
        clock.now.return_value = self.now.to_pydatetime()
        self.config = {"pine_sha256": "abc", "warmup": 1, "timeframes": ["4H"],
                       "instruments": [SPX]}
        self.bars = pd.DataFrame(
            dict(open=10., high=12., low=9., close=11., volume=1.),
            index=pd.DatetimeIndex([OPEN, EXTRA, NEXT_OPEN, NEXT_AFTERNOON], name="time"),
        )
        self.bars.loc[EXTRA, ["open", "high", "low", "close"]] = [99., 102., 98., 100.]

    def test_known_artifact_excluded_and_next_session_checkpoint_advances(self):
        store = Store(OPEN)
        with patch("market_signal_monitor.scanner.calculate", wraps=calculate) as calc:
            report = run(self.config, mode="live", since=OPEN.isoformat(), now=self.now,
                         fetcher=lambda *args: self.bars, client=Mock(), status_store=store)
        self.assertEqual(report["errors"], [])
        stream = report["streams"][0]
        self.assertEqual(stream["status"], "fetched_and_computed")
        self.assertEqual(stream["latest_processed_bar"], NEXT_AFTERNOON.isoformat())
        self.assertEqual(stream["freshness"]["missing_count"], 0)
        self.assertEqual(len(store.successes), 1)
        self.assertEqual(store.successes[0][1], NEXT_AFTERNOON)
        self.assertEqual(store.failures, [])
        calc.assert_called_once()
        pd.testing.assert_frame_equal(calc.call_args.args[0], self.bars.drop(index=EXTRA))
        self.assertIn(EXTRA, self.bars.index)
        exclusions = [w for w in report["warnings"]
                      if w["kind"] == "excluded_post_close_provider_bar"]
        self.assertEqual(len(exclusions), 1)
        self.assertEqual(exclusions[0]["stream"], "SPX:4H")
        self.assertIn(EXTRA.isoformat(), exclusions[0]["warning"])

    def test_exclusion_keeps_real_next_session_gap_and_blocks_checkpoint(self):
        bars = self.bars.drop(index=NEXT_OPEN)
        store, client = Store(OPEN), Mock()
        with patch("market_signal_monitor.scanner.calculate") as calc:
            report = run(self.config, mode="live", since=OPEN.isoformat(), now=self.now,
                         fetcher=lambda *args: bars, client=client, status_store=store)
        self.assertEqual(report["streams"][0]["status"], "skipped_data_gap")
        self.assertEqual(store.successes, [])
        self.assertIn(NEXT_OPEN.isoformat(), store.failures[0][2])
        self.assertEqual(report["events"], [])
        client.append.assert_not_called()
        calc.assert_not_called()

    def test_unknown_post_close_timestamps_still_fail_validation(self):
        for unexpected in (EXTRA + pd.Timedelta(minutes=30),
                           NEXT_CLOSE + pd.Timedelta(minutes=30)):
            with self.subTest(unexpected=unexpected):
                bars = self.bars.rename(index={EXTRA: unexpected}).sort_index()
                report = run(self.config, since=OPEN.isoformat(), now=self.now,
                             fetcher=lambda *args: bars)
                self.assertEqual(report["errors"][0]["kind"], "bar_validation")
                self.assertEqual(report["streams"][0]["status"], "failed")
