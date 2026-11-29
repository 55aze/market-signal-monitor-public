"""Independent live progress and durable gap ledger (opt-in rollout).

The ledger records expected opens, not synthetic candles. A successful fetch
may advance descriptive structure while historical continuity stays frozen.
Historical signal reconciliation is intentionally not claimed by this module.
"""
import pandas as pd
from .freshness import assess_freshness


def reconcile(bars_index, instrument, timeframe, now, latest, continuous,
              previous=None, enabled=True):
    previous = previous or {}
    actual = pd.Timestamp(latest)
    processed = previous.get("processed_through")
    if processed and actual < pd.Timestamp(processed):
        raise ValueError("Provider returned data older than committed live structure")
    if continuous is not None and actual < pd.Timestamp(continuous):
        raise ValueError("Provider returned data older than verified continuity")
    # Recheck from durable continuity, even if the original checkpoint is no
    # longer in the provider window. All missing opens are retained, not just
    # the twelve display entries. The historical range may be unverified.
    freshness = assess_freshness(bars_index, instrument, timeframe, now, latest,
        previous_through=continuous, enabled=enabled, include_all=True)
    missing = set(freshness.pop("all_missing_bar_opens", []))
    returned = {pd.Timestamp(x).isoformat() for x in bars_index if x <= actual}
    ledger = dict(previous.get("open_gaps", {}))
    resolved = set(ledger) & returned
    for at in resolved:
        ledger.pop(at)
    for at in missing:
        if at not in ledger:
            ledger[at] = {"first_seen": pd.Timestamp(now).isoformat(),
                          "reason": "expected_native_bar_missing"}
    # Do not lose historical gaps when a source no longer returns that range
    # or its calendar cannot currently be verified.
    unverified = (freshness["status"] == "unverifiable" or
                  (continuous is not None and
                   (pd.Timestamp(continuous) < bars_index[0] or
                    pd.Timestamp(continuous) not in bars_index)))
    interior = sorted(at for at in ledger if pd.Timestamp(at) <= actual)
    tail = sorted(at for at in ledger if pd.Timestamp(at) > actual)
    # Advancing this checkpoint requires proven continuity AND completed
    # historical reconciliation. Phase one never closes a historical repair
    # merely because the missing timestamps reappeared.
    pending_replay = sorted(set(previous.get("pending_replay", [])) | resolved)
    blocked = bool(interior or pending_replay or unverified)
    through = (pd.Timestamp(continuous).isoformat() if continuous is not None else None)
    if not blocked and freshness["status"] in ("current", "stale_tail"):
        through = actual.isoformat()
    elif continuous is not None and interior and not pending_replay and not unverified:
        first_gap = pd.Timestamp(interior[0])
        valid = [x for x in bars_index if pd.Timestamp(continuous) <= x < first_gap]
        if valid:
            through = max(valid).isoformat()
    coverage = dict(freshness)
    coverage["status"] = ("unverifiable" if freshness["status"] == "unverifiable"
                          else "stale_tail" if tail else "current")
    coverage.update(historical_gap=blocked, missing_count=len(ledger),
                    missing_bar_opens=sorted(ledger)[:12],
                    missing_truncated=len(ledger) > 12,
                    structure_quality="provisional_history_gap" if blocked else "native",
                    signal_quality="withheld_pending_reconciliation" if blocked else "normal",
                    pending_replay_count=len(pending_replay),
                    processed_through=actual.isoformat(), continuous_through=through)
    state = dict(version=1, expected_through=freshness["expected_latest"],
                 available_through=actual.isoformat(), processed_through=actual.isoformat(),
                 continuous_through=through, open_gaps=ledger,
                 pending_replay=pending_replay, history_unverified=unverified,
                 checked_at=pd.Timestamp(now).isoformat())
    return coverage, state
