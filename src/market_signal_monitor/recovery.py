"""Independent live progress and durable gap ledger (opt-in rollout).

The ledger records expected opens, not synthetic candles. A successful fetch
may advance descriptive structure while historical continuity stays frozen.
Historical signal reconciliation is intentionally not claimed by this module.
"""
import pandas as pd
from .freshness import assess_freshness
from .recovery_revisions import observe_changes, unpack_fingerprints
from .calendar_exceptions import calendar_exclusion


def recovery_enabled_for(config, instrument, timeframe):
    """Retain the existing 30m rollout and allow explicitly named higher-TF streams."""
    if not config.get('nonblocking_gap_recovery'):
        return False
    if timeframe == '30m':
        return instrument['id'] in config.get('nonblocking_gap_recovery_instruments',
                                              [i['id'] for i in config['instruments']])
    return f"{instrument['id']}:{timeframe}" in config.get('nonblocking_gap_recovery_streams', ())


def reconcile(bars_index, instrument, timeframe, now, latest, continuous,
              previous=None, enabled=True, bars=None, fingerprint_limit=5000):
    previous = previous or {}
    actual = pd.Timestamp(latest)
    source_identity = [instrument["id"],instrument["exchange"],instrument["symbol"],
                       bool(instrument.get("extended_session")),timeframe]
    if previous.get("source_identity") and previous["source_identity"] != source_identity:
        raise ValueError("Recovery source identity changed; explicit migration required")
    processed = previous.get("processed_through")
    if processed and actual < pd.Timestamp(processed):
        raise ValueError("Provider returned data older than committed live structure")
    if continuous is not None and actual < pd.Timestamp(continuous):
        raise ValueError("Provider returned data older than verified continuity")
    # First scan checks from the legacy continuity watermark. Later scans check
    # from committed processed progress while retaining exact older gaps.
    scan_checkpoint = pd.Timestamp(processed) if processed else continuous
    freshness = assess_freshness(bars_index, instrument, timeframe, now, latest,
        previous_through=scan_checkpoint, enabled=enabled, include_all=True)
    missing = set(freshness.pop("all_missing_bar_opens", []))
    returned = {pd.Timestamp(x).isoformat() for x in bars_index if x <= actual}
    ledger = {at:dict(info) for at,info in previous.get("open_gaps", {}).items()}
    resolved_evidence = dict(previous.get("resolved_gaps", {}))
    resolved = set(ledger) & returned
    historical_resolved = {at for at in resolved if processed and
                           pd.Timestamp(at) <= pd.Timestamp(processed)}
    for at in resolved:
        resolved_evidence[at] = {**ledger.pop(at), "recovered_at":pd.Timestamp(now).isoformat()}
    # Calendar corrections are not recovered candles. Retain their original
    # evidence separately, and never erase an observed-bar disappearance.
    calendar_excluded = dict(previous.get('calendar_excluded_gaps', {}))
    if enabled and freshness['verification'] == 'provider_week':
        candidates = {at: calendar_exclusion(instrument, timeframe, at)
                      for at, entry in ledger.items()
                      if entry.get('reason') == 'expected_native_bar_missing'}
        candidates = {at: reason for at, reason in candidates.items() if reason}
        if candidates:
            old_observations = unpack_fingerprints(previous.get('bar_fingerprints'))
            for at, reason in candidates.items():
                if at in old_observations:
                    continue
                calendar_excluded[at] = {**ledger.pop(at), 'excluded_at': pd.Timestamp(now).isoformat(),
                                         'calendar_reason': reason}
    for at in missing:
        if at not in ledger:
            ledger[at] = {"first_seen": pd.Timestamp(now).isoformat(),
                          "reason": "expected_native_bar_missing"}
    revisions = dict(previous.get("bar_revision_evidence",{}))
    changed = {}
    packed = previous.get("bar_fingerprints")
    if bars is not None:
        removed, changed, packed = observe_changes(bars,actual,previous,max_bars=fingerprint_limit)
        for at in removed:
            ledger.setdefault(at,{"first_seen":pd.Timestamp(now).isoformat(),
                                  "reason":"previously_observed_native_bar_missing"})
        for at,change in changed.items():
            revisions[at] = {**change,"observed_at":pd.Timestamp(now).isoformat()}
    for at,entry in ledger.items():
        if pd.Timestamp(at) >= bars_index[0]:
            entry["attempts"] = entry.get("attempts",0)+1
            entry["last_checked"] = pd.Timestamp(now).isoformat()
            entry["last_result"] = "missing_in_response"
        else:
            entry["last_result"] = "outside_returned_window"
    # Do not lose historical gaps when a source no longer returns that range
    # or its calendar cannot currently be verified.
    unverified = (bool(previous.get("history_unverified")) or
                  freshness["status"] == "unverifiable" or
                  (scan_checkpoint is not None and
                   (pd.Timestamp(scan_checkpoint) < bars_index[0] or
                    pd.Timestamp(scan_checkpoint) not in bars_index)))
    if previous.get("history_unverified") and continuous is not None and pd.Timestamp(continuous) in bars_index:
        audit = assess_freshness(bars_index,instrument,timeframe,now,latest,
                                 previous_through=continuous,enabled=enabled,include_all=True)
        if audit["status"] != "unverifiable":
            unverified = False
            for at in audit.get("all_missing_bar_opens",[]):
                ledger.setdefault(at,{"first_seen":pd.Timestamp(now).isoformat(),
                                      "reason":"expected_native_bar_missing"})
    interior = sorted(at for at in ledger if pd.Timestamp(at) <= actual)
    tail = sorted(at for at in ledger if pd.Timestamp(at) > actual)
    # Advancing this checkpoint requires proven continuity AND completed
    # historical reconciliation. Phase one never closes a historical repair
    # merely because the missing timestamps reappeared.
    pending_replay = sorted(set(previous.get("pending_replay", [])) | historical_resolved | set(changed))
    blocked = bool(interior or pending_replay or unverified)
    through = (pd.Timestamp(continuous).isoformat() if continuous is not None else None)
    if not blocked and freshness["status"] in ("current", "stale_tail"):
        through = actual.isoformat()
    elif continuous is not None and interior and not unverified:
        first_gap = pd.Timestamp(interior[0])
        if first_gap <= pd.Timestamp(continuous):
            # A prior accepted observation disappeared: continuity itself must
            # be corrected, even while the processed watermark stays monotonic.
            valid = [x for x in bars_index if x < first_gap]
            through = max(valid).isoformat() if valid else None
        elif not pending_replay:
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
                    data_gap_present=bool(interior or unverified),
                    historical_replay_pending=bool(pending_replay),
                    calendar_excluded_gap_count=len(calendar_excluded),
                    processed_through=actual.isoformat(), continuous_through=through)
    state = dict(version=1, source_identity=source_identity, expected_through=freshness["expected_latest"],
                 available_through=actual.isoformat(), processed_through=actual.isoformat(),
                 continuous_through=through, open_gaps=ledger,
                 pending_replay=pending_replay, history_unverified=unverified,
                 live_event_ids=list(previous.get("live_event_ids", [])),
                 classification_active=bool(previous.get("classification_active") or blocked),
                 resolved_gaps=resolved_evidence, bar_revision_evidence=revisions,
                 calendar_excluded_gaps=calendar_excluded,
                 bar_fingerprints=packed,
                 replay_journal=list(previous.get("replay_journal", [])),
                 pending_history_ids=dict(previous.get("pending_history_ids",{})),
                 historical_written_ids=list(previous.get("historical_written_ids",[])),
                 historical_resolved_ids=dict(previous.get("historical_resolved_ids",{})),
                 historical_catchup_start=previous.get("historical_catchup_start"),
                 replay_status=previous.get("replay_status"),
                 historical_reconciled_through=previous.get("historical_reconciled_through"),
                 checked_at=pd.Timestamp(now).isoformat())
    return coverage, state
