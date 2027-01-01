"""Narrow expected-open corrections, independent of actual native observations.

ICE FX Indexes Methodology (section 4.1): Christmas and New Year's Day
are not DXY calculation/publication days.
https://www.ice.com/publicdocs/data/ICE_FX_Indexes_Methodology.pdf

OANDA:XAUUSD: https://www.oanda.com/au-en/trading/holiday-trading-hours/
TradingView native labels, run 53084652569 job 164382109115. The Dec 24
18:30 UTC short bar exists. 30m sessions begin at 23Z, 4H/D labels at
22Z. Apply only to expected slots, never to observed bars.

Apply only to the exact audited TVC:DXY winter Friday native expected
labels for 2026-12-25 and 2027-01-01. Never filter returned candles, move
their confirmation timestamps, infer FX_IDC closures, or certify weekly
closes early. Observed holidays on other dates require separate evidence.
"""
import pandas as pd

_DXY_CLOSED_DATES = {"2026-12-25", "2027-01-01"}
_DXY_HOLIDAY = "ice_dxy_index_holiday_expected_open_v1"


def _gold_closed(timeframe, at):
    if at.second or at.microsecond or at.nanosecond:
        return False
    for date in ("2026-12-25", "2027-01-01"):
        midnight = pd.Timestamp(date, tz="UTC")
        label = midnight - pd.Timedelta(hours=2)
        if timeframe == "1D" and at == label:
            return True
        if timeframe == "4H" and label <= at < label + pd.Timedelta(days=1):
            return (at - label) % pd.Timedelta(hours=4) == pd.Timedelta(0)
        if timeframe == "30m" and at.minute in (0, 30):
            if midnight - pd.Timedelta(hours=1) <= at < midnight + pd.Timedelta(hours=22):
                return True
            if date == "2026-12-25" and at.date().isoformat() == "2026-12-24" and 19 <= at.hour < 22:
                return True
    return False


def calendar_exclusion(instrument, timeframe, stamp):
    """Return a documented reason only for an excluded expected open."""
    feed = (instrument.get("id"), instrument.get("exchange"), instrument.get("symbol"))
    if feed not in {("DXY", "TVC", "DXY"), ("XAUUSD", "OANDA", "XAUUSD")} or instrument.get("extended_session"):
        return None
    at = pd.Timestamp(stamp)
    if at.tzinfo is None:
        raise ValueError("Calendar exception requires aware timestamp")
    at = at.tz_convert("UTC")
    if feed[0] == "XAUUSD":
        return "oanda_gold_winter_2026_27_v1" if _gold_closed(timeframe, at) else None
    if at.date().isoformat() not in _DXY_CLOSED_DATES or at.second or at.microsecond or at.nanosecond:
        return None
    minute = at.hour * 60 + at.minute
    if timeframe == "30m":
        excluded = 30 <= minute <= 21 * 60 + 30 and minute % 30 == 0
    elif timeframe == "4H":
        excluded = 0 <= minute <= 20 * 60 and minute % 240 == 0
    elif timeframe == "1D":
        excluded = minute == 0
    else:
        excluded = False
    return _DXY_HOLIDAY if excluded else None


def needs_calendar_recheck(instrument, timeframe, previous):
    """Re-evaluate an already persisted stale assessment once, even if not due."""
    if not isinstance(previous, dict):
        return False
    if (previous.get("status") == "unverifiable"
            and previous.get("verification") == "audit_calendar_expired_or_out_of_scope"):
        from .audited_sessions import native_policy
        return native_policy(instrument) is not None
    if previous.get("status") not in ("stale_tail", "interior_gap"):
        return False
    candidates = list(previous.get("missing_bar_opens") or [])
    if previous.get("expected_latest"):
        candidates.append(previous["expected_latest"])
    return any(calendar_exclusion(instrument, timeframe, at) for at in candidates)
