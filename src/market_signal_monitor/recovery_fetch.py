"""Bounded deeper fetch for a durable gap outside the normal rolling window."""
import pandas as pd
from .confirmation import confirmation_times
from .freshness import _expected


def deep_fetch_request(previous, bars, instrument, timeframe, now,
                       default_bars, max_bars=12000, retry_hours=6):
    candidates = list(previous.get("open_gaps", {}))+list(previous.get("pending_replay", []))
    if previous.get("historical_catchup_start"):
        candidates.append(previous["historical_catchup_start"])
    if not candidates:
        return None
    oldest = min(pd.Timestamp(x) for x in candidates)
    # Missing opens in the normal response are already retried by that fetch.
    if oldest >= bars.index[0]:
        return None
    last = previous.get("deep_attempt", {}).get("at")
    if last and pd.Timestamp(now)-pd.Timestamp(last) < pd.Timedelta(hours=retry_hours):
        return None
    # Bound the requested history; extra preceding bars allow indicator replay.
    expected,_ = _expected(instrument,timeframe,oldest,pd.Timestamp(now))
    estimate = len(expected) if expected is not None else int(
        (pd.Timestamp(now)-oldest)/pd.Timedelta(minutes=30))
    requested = min(int(max_bars),max(int(default_bars)+1,estimate+int(default_bars)))
    if requested <= int(default_bars):
        return None
    return {"at":pd.Timestamp(now).isoformat(), "oldest":oldest.isoformat(),
            "requested_bars":requested, "result":"pending"}


def deeper_fetch(fetcher, bars, instrument, timeframe, now, attempt, native_fetcher=None):
    """A failed bounded recovery fetch must never discard a successful live fetch."""
    attempt = dict(attempt)
    try:
        if native_fetcher is not None and fetcher is native_fetcher:
            extra = fetcher(instrument,timeframe,attempt["requested_bars"],timeout=25,attempts=1)
        else:
            extra = fetcher(instrument,timeframe,attempt["requested_bars"])
        if (extra.empty or not extra.index.is_unique or not extra.index.is_monotonic_increasing
                or extra.index[-1] < bars.index[-1] or extra.index[-1] > pd.Timestamp(now)
                or extra.index[0] >= bars.index[0] or not bars.index.isin(extra.index).all()):
            raise ValueError("deeper response does not extend current native history")
        # Validate the deeper response before replacing the already available
        # live data. Native source/session identity is unchanged.
        confirmation_times(extra,instrument,timeframe,strict_since=extra.index[0])
        attempt.update(result="returned", first_returned=extra.index[0].isoformat(),
                       last_returned=extra.index[-1].isoformat(),
                       bars=len(extra))
        return extra,attempt
    except (ValueError,RuntimeError,OSError) as exc:
        attempt.update(result="failed",error=str(exc)[:500])
        return bars,attempt
