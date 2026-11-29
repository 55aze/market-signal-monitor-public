"""Historical signal replay with stable logical identities and immutable revisions.

Replay is limited to verified, completed native bars. An unready decision is
never treated as evidence that an earlier signal should be invalidated.
"""
from copy import deepcopy
import hashlib
import json
import math
import pandas as pd
from .confirmation import confirmation_times
from .events import extract_events
from .indicator import calculate
from .recovery_signals import suffix_evidence, stable_masks

DIRECTIONS = {"DXDX":"Bottom","DBJGXC":"Sell"}
MATERIAL = ("timestamp","signal","price","technical","snapshot",
            "confirmation_at","value_unit")


def replay_plan(bars,instrument,timeframe,now,latest,version,previous,recovery):
    pending = recovery.get("pending_replay",[])
    if not pending:
        return None,"no_pending_revision"
    start = min(pd.Timestamp(at) for at in pending)
    end = min(pd.Timestamp(previous.get("processed_through") or latest),latest)
    suffix = suffix_evidence(bars,instrument,timeframe,now,latest)
    if suffix is None or start not in suffix.index or end < start:
        return None,"affected_history_not_in_verified_contiguous_response"
    alt = suffix.iloc[26:]
    if start not in alt.index or end not in alt.index:
        return None,"insufficient_pre_revision_history"
    primary, alternate = calculate(suffix),calculate(alt)
    masks = stable_masks(primary,alternate)
    confirmations = confirmation_times(alt,instrument,timeframe,strict_since=alt.index[0])
    scope = masks.loc[start:end]
    if scope.empty:
        return None,"no_evaluable_history"
    eligible = {at.isoformat():[DIRECTIONS[k] for k in DIRECTIONS if bool(row[k])]
                for at,row in scope.iterrows()}
    events = extract_events(alt,alternate,instrument,timeframe,version,now,
        since=start.isoformat(),backfill=False,warmup=0,confirmations=confirmations,
        readiness=masks)
    events = [e for e in events if start <= pd.Timestamp(e["timestamp"]) <= end]
    for event in events:
        event.update(backfill=True,data_quality="observed_suffix_seed_agreement",
                     historical_replay=True)
    return {"start":start.isoformat(),"end":end.isoformat(),"eligible":eligible,
            "events":events,"complete":bool(scope.to_numpy().all()),
            "unready_decisions":int((~scope.to_numpy()).sum())},"ready"


def material(event):
    return {k:deepcopy(event.get(k)) for k in MATERIAL}


def same(a,b):
    if isinstance(a,bool) or isinstance(b,bool):
        return a == b
    if isinstance(a,(int,float)) and isinstance(b,(int,float)):
        return math.isclose(a,b,rel_tol=1e-8,abs_tol=1e-10)
    if isinstance(a,dict) and isinstance(b,dict):
        return a.keys()==b.keys() and all(same(a[k],b[k]) for k in a)
    if isinstance(a,list) and isinstance(b,list):
        return len(a)==len(b) and all(same(x,y) for x,y in zip(a,b))
    return a==b


def revision_state(event):
    return event.get("_reconciliation",{}).get("state","active")


def revised_payload(existing,candidate,now):
    """Return one idempotent canonical update, or None for an unchanged result."""
    if existing is None and candidate is None:
        return None
    state = "active" if candidate is not None else "invalidated"
    prior_state = revision_state(existing) if existing is not None else None
    if existing is not None and candidate is not None and existing["event_id"] != candidate["event_id"]:
        raise ValueError("Historical revision cannot change logical event identity")
    if existing is not None and prior_state == state and (
            candidate is None or same(material(existing),material(candidate))):
        return None
    old = existing or {}
    journal = deepcopy(old.get("_reconciliation",{}).get("history",[]))
    previous_id = old.get("_reconciliation",{}).get("revision_id")
    if candidate is None:
        new = deepcopy(old)
        kind = "invalidated"
    else:
        new = deepcopy(candidate)
        kind = "discovered" if existing is None else "reactivated" if prior_state=="invalidated" else "revised"
        if existing is not None:
            # Delivery/first observation provenance remains original.
            new["first_seen"] = old["first_seen"]
            new["backfill"] = old["backfill"]
        else:
            new["backfill"] = True
    new.pop("_reconciliation",None)
    after = material(new) if state=="active" else None
    revision_id = hashlib.sha256(json.dumps([new["event_id"],previous_id,state,after],
                    sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()[:32]
    journal.append(dict(revision_id=revision_id,kind=kind,observed_at=now,
                        before_state=prior_state,state=state,
                        before=material(old) if existing is not None else None,after=after))
    new["_reconciliation"] = dict(state=state,revision_id=revision_id,history=journal)
    return new


def revision_summaries(event,reported=False):
    """Replayable correction records. Never use delivery time as market time."""
    result = []
    for item in event.get("_reconciliation",{}).get("history",[]):
        data = item["after"] or item["before"] or {}
        result.append(dict(revision_id=item["revision_id"],kind=item["kind"],
            observed_at=item["observed_at"],state=item["state"],event_id=event["event_id"],
            ticker=event["ticker"],timeframe=event["timeframe"],signal=event["signal"],
            bar_at=event["timestamp"],confirmation_at=data.get("confirmation_at"),
            price=data.get("price") if item["state"]=="active" else None,
            previous_price=(item.get("before") or {}).get("price"),
            value_unit=event.get("value_unit","Price"),
            notice_required=item["kind"]!="discovered" and (reported or not event["backfill"])))
    return result


def queue_historical(events,previous,recovery):
    """Keep catch-up writes off the critical path, with durable exact identities."""
    pending = dict(previous.get("pending_history_ids",{}))
    written = set(previous.get("historical_written_ids",[]))
    candidates = []
    for event in events:
        if (not event.get("backfill") or event["event_id"] in written
                or event["event_id"] in previous.get("historical_resolved_ids",{})):
            continue
        pending[event["event_id"]] = event["timestamp"]
        candidates.append(event)
    recovery["pending_history_ids"] = pending
    recovery["historical_written_ids"] = sorted(written)
    recovery["historical_catchup_start"] = min(pending.values()) if pending else None
    return sorted(candidates,key=lambda e:(e["timestamp"],e["event_id"]))


def historical_written(recovery,event_id):
    pending = recovery["pending_history_ids"]
    pending.pop(event_id,None)
    recovery["historical_written_ids"] = sorted(set(recovery["historical_written_ids"])|{event_id})
    recovery["historical_catchup_start"] = min(pending.values()) if pending else None


def finish_replay(recovery,freshness,result,now):
    """Advance historical continuity only after the canonical event writes finish."""
    journal = {r["revision_id"]:r for r in recovery.get("replay_journal",[])}
    journal.update({r["revision_id"]:r for r in result["journal"]})
    recovery["replay_journal"] = sorted(journal.values(),key=lambda r:(r["observed_at"],r["revision_id"]))
    recovery["replay_status"] = {k:v for k,v in result.items() if k!="journal"}
    recovery["replay_status"]["checked_at"] = now
    if not result["complete"]:
        return
    recovery["pending_replay"] = []
    # A completed canonical replay resolves even candidates which disappeared
    # before their initial historical write. Do not keep an impossible queue.
    pending = recovery.get("pending_history_ids",{})
    resolved = dict(recovery.get("historical_resolved_ids",{}))
    for eid,at in list(pending.items()):
        if pd.Timestamp(result["start"])<=pd.Timestamp(at)<=pd.Timestamp(result["end"]):
            resolved[eid] = {"at":at,"reason":"canonical_replay_completed","checked_at":now}
            pending.pop(eid)
    recovery["historical_resolved_ids"] = resolved
    recovery["historical_catchup_start"] = min(pending.values()) if pending else None
    recovery["historical_reconciled_through"] = result["end"]
    latest = pd.Timestamp(recovery["processed_through"])
    interior = any(pd.Timestamp(at)<=latest for at in recovery["open_gaps"])
    freshness["pending_replay_count"] = 0
    freshness["historical_replay_pending"] = False
    if not interior and not recovery["history_unverified"]:
        recovery["continuous_through"] = recovery["processed_through"]
        freshness["continuous_through"] = recovery["continuous_through"]
        freshness["historical_gap"] = False
        freshness["data_gap_present"] = False
        freshness["structure_quality"] = "native_recomputed"
