"""Signal eligibility after an old missing bar, independent of continuity.

Never synthesize candles or change Pine formulas. Compare two causal calculations
started inside the same verified contiguous suffix. Observed dependency readiness
and numerical agreement are evidence, not a guarantee of TradingView parity.
"""
import numpy as np
import pandas as pd
from .freshness import assess_freshness
from .history import dependency_masks
from .indicator import calculate
from .events import extract_events


def suffix_evidence(bars, instrument, timeframe, now, latest):
    """Find the latest verified contiguous segment in this provider response."""
    freshness = assess_freshness(bars.index, instrument, timeframe, now, latest,
                                previous_through=bars.index[0], include_all=True)
    if freshness["status"] == "unverifiable":
        return None
    missing = [pd.Timestamp(x) for x in freshness.get("all_missing_bar_opens", [])
               if pd.Timestamp(x) <= latest]
    suffix = bars.loc[bars.index > max(missing)] if missing else bars
    if len(suffix) <= 26 or latest not in suffix.index:
        return None
    return suffix


def stable_masks(first, second):
    """Require independent seeds, observed crossings, and agreement on dependencies."""
    left = first.loc[second.index]
    ready = dependency_masks(first).loc[second.index] & dependency_masks(second)
    shared = ["D", "A", "M"]
    for signal, columns in (
        ("DXDX", ["CC1", "CC2", "CC3", "DIFL1", "DIFL2", "DIFL3"]),
        ("DBJGXC", ["CH1", "CH2", "CH3", "DIFH1", "DIFH2", "DIFH3"]),
    ):
        a, b = left[shared+columns].to_numpy(dtype=float), second[shared+columns].to_numpy(dtype=float)
        # Strict numerical agreement on the signal inputs, not an EMA error
        # certificate. Exact sign and Boolean decisions must also agree.
        close = np.isclose(a,b,rtol=1e-8,atol=1e-10).all(axis=1)
        signs = (np.sign(a[:,:3]) == np.sign(b[:,:3])).all(axis=1)
        exact = left[signal].to_numpy() == second[signal].to_numpy()
        stable = pd.Series(close & signs,index=second.index).rolling(3).sum().eq(3)
        ready[signal] &= stable & exact
    return ready


def recovery_events(bars, instrument, timeframe, now, latest, version,
                    activation, previous, recovery):
    """Return stable observed-suffix signals and a durable classification.

    The first gap-aware scan is historical catch-up, not a new live event.
    After it, new events beyond committed progress are live candidates; later
    discoveries in already processed history remain historical. Live IDs are
    replayed until the existing ticker outbox can consume them.
    """
    suffix = suffix_evidence(bars, instrument, timeframe, now, latest)
    evidence = {"quality":"withheld_suffix_dependencies", "ready":{}}
    if suffix is None:
        return [], evidence
    primary, alternate = calculate(suffix), calculate(suffix.iloc[26:])
    if latest not in alternate.index:
        return [], evidence
    masks = stable_masks(primary, alternate)
    evidence.update(history_start=suffix.index[0].isoformat(),
                    alternate_seed_start=alternate.index[0].isoformat(),
                    ready={k:bool(masks.loc[latest,k]) for k in masks},
                    quality="observed_suffix_seed_agreement" if masks.loc[latest].all()
                            else "partial_suffix_dependency_readiness")
    # Preserve native close confirmation; never infer completion from a gap.
    from .confirmation import confirmation_times
    confirmations = confirmation_times(suffix.iloc[26:], instrument, timeframe,
                                       strict_since=alternate.index[0])
    events = extract_events(suffix.iloc[26:], alternate, instrument, timeframe,
                            version, now, since=activation, backfill=False,
                            warmup=0, confirmations=confirmations, readiness=masks)
    classify_events(events,previous,recovery,quality="observed_suffix_seed_agreement")
    return events,evidence


def classify_events(events,previous,recovery,quality=None):
    """Keep historical discoveries silent even after the gap has been closed."""
    old_progress = previous.get("processed_through")
    live_ids = set(previous.get("live_event_ids", []))
    for event in events:
        eid = event["event_id"]
        if old_progress and pd.Timestamp(event["timestamp"]) > pd.Timestamp(old_progress):
            live_ids.add(eid)
        event["backfill"] = eid not in live_ids
        if quality:
            event["data_quality"] = quality
            event["historical_gap_present"] = True
    recovery["live_event_ids"] = sorted(live_ids)
    return events
