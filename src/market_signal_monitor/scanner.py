"""One bounded scan; orchestration belongs to GitHub Actions or another worker."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import pandas as pd
from .data import read_bars
from .indicator import calculate
from .events import extract_events, indicator_version
from .curve import curve_closes
from .notion import Notion
from .snapshot import snapshot
from .confirmation import confirmation_times, has_close_policy, policy_id
from .freshness import assess_freshness, gap_error, scan_due
from .history import POLICY, dependency_masks, history_evidence
from .recovery import reconcile, recovery_enabled_for
from .calendar_exceptions import needs_calendar_recheck
from .recovery_signals import recovery_events, classify_events
from .recovery_fetch import deep_fetch_request, deeper_fetch
from .history_reconcile import replay_plan, queue_historical, historical_written, finish_replay


class InsufficientHistoryWarning(RuntimeError):
    """A configured stream cannot be evaluated because the provider has too little history.

    This is an expected per-stream limitation (for example a young ticker on 1W), not a
    scanner/runtime failure. The run should stay green while preserving the warning.
    """


def fetch_worker(instrument, timeframe, bars, timeout=60, attempts=3):
    with tempfile.TemporaryDirectory() as folder:
        output = str(Path(folder) / "bars.csv")
        command = [sys.executable, "-m", "market_signal_monitor.cli", "fetch", instrument["symbol"],
                   instrument["exchange"], timeframe, output, "--bars", str(bars)]
        if instrument.get("extended_session"):
            command.append("--extended")
        failures = []
        for attempt in range(1, attempts + 1):
            try:
                result = subprocess.run(command, env={**os.environ, "TZ": "UTC"}, capture_output=True,
                                        text=True, timeout=timeout)
            except subprocess.TimeoutExpired:
                failures.append(f"attempt {attempt}: exceeded {timeout}s")
                continue
            if result.returncode == 0:
                return read_bars(output)
            detail = " ".join((result.stderr or result.stdout or "no diagnostic").split())[-500:]
            failures.append(f"attempt {attempt}: exit {result.returncode}: {detail}")
        raise RuntimeError("TradingView fetch failed after " + str(attempts)
                           + " attempts; no source fallback; " + " | ".join(failures))


def curve_snapshots(frames):
    snapshots = {}
    for timeframe in {key[1] for key in frames}:
        maturities = ("US02Y", "US05Y", "US10Y", "US30Y")
        if any((name, timeframe) not in frames for name in maturities):
            continue
        yields, availability = {}, []
        for name in maturities:
            bars = frames[name, timeframe]
            yields[name] = bars.close.iloc[:-1]
            availability.append(pd.Series(bars.index[1:], index=bars.index[:-1], name=name))
        curve = curve_closes(yields)
        available = pd.concat(availability, axis=1, join="inner").max(axis=1)
        curve["available_at"] = available.reindex(curve.index)
        snapshots[timeframe] = curve
    return snapshots


def attach_curve(event, curves):
    curve = curves.get(event["timeframe"])
    if curve is None:
        event["curve_status"] = "unavailable_for_timeframe"
        return
    cutoff = pd.Timestamp(event.get("confirmation_at") or event["next_bar_at"])
    eligible = curve.loc[curve.available_at <= cutoff]
    if eligible.empty:
        event["curve_status"] = "no_prior_aligned_observation"
        return
    row = eligible.iloc[-1]
    event["curve_status"] = "prior_aligned_tv_yield_closes"
    event["curve"] = {"bar_timestamp": eligible.index[-1].isoformat(),
                      "available_at": row.available_at.isoformat(),
                      "age_seconds": (cutoff - row.available_at).total_seconds(),
                      "source": "TVC; yield levels in percent, spreads in bp",
                      **{key: float(value) for key, value in row.items() if key != "available_at"}}


def _warmup_for(config, timeframe):
    warmup = config.get("warmup", 500)
    if isinstance(warmup, dict):
        return int(warmup.get(timeframe, warmup.get("default", 500)))
    return int(warmup)


def _expected_us_daily_open_candidate(instrument, timeframe, stamp, fetch_now):
    """Allow only the known TV pre-open placeholder: today's 09:30 ET US daily label."""
    if timeframe != "1D" or instrument.get("exchange") not in {"NASDAQ", "NYSE", "AMEX", "CBOE"}:
        return False
    wall = pd.Timestamp(stamp).tz_convert("America/New_York")
    now_wall = pd.Timestamp(fetch_now).tz_convert("America/New_York")
    return (wall.date() == now_wall.date() and wall.hour == 9 and wall.minute == 30)


def _exclude_spx_early_close_artifact(bars, instrument, timeframe):
    """Exclude the observed post-close label without re-timing its OHLC."""
    if (timeframe not in {"30m", "4H"} or instrument.get("extended_session")
            or (instrument.get("id"), instrument.get("exchange"), instrument.get("symbol"))
            != ("SPX", "SP", "SPX")):
        return bars, None
    # NYSE closed at 18:00 UTC on 2026-11-27. The production SP:SPX
    # regular-session 30m and 4H feeds returned this 18:30 UTC stamp; its
    # provenance is unknown, but it cannot be used as a regular-session candle.
    # Leave other dates, streams and exact session-close labels untouched.
    stamp = pd.Timestamp("2026-11-27T18:30:00Z")
    if stamp not in bars.index:
        return bars, None
    return bars.drop(index=stamp), stamp.isoformat()


def run(config, *, mode="dry-run", since=None, selected=None, limit=None,
        fetcher=fetch_worker, client=None, now=None, status_store=None, ticker_store=None):
    run_started = time.monotonic()
    if mode not in ("dry-run", "live", "backfill"):
        raise ValueError("Unknown mode")
    now = pd.Timestamp(now or datetime.now(timezone.utc))
    if mode == "backfill" and "backfill_months" in config:
        from .backfill import run_backfill
        if client is None:
            raise ValueError("Notion client required for writes")
        return run_backfill(config, client=client, fetcher=fetcher,
                            selected=selected, limit=limit, now=now)
    historical = mode == "backfill" or (mode == "dry-run" and not since)
    if mode == "live" and not since:
        raise ValueError("Set MONITOR_SINCE to a fixed UTC activation time before live scans")
    if since:
        start = pd.Timestamp(since)
        if start.tzinfo is None or start > now:
            raise ValueError("MONITOR_SINCE must include a timezone and not be in the future")
    instruments = config["instruments"]
    if selected:
        unknown = set(selected) - {i["id"] for i in instruments}
        if unknown:
            raise ValueError(f"Unknown instruments: {sorted(unknown)}")
        instruments = [i for i in instruments if i["id"] in selected]
    if client and mode != "dry-run":
        client.preflight()
    elif mode != "dry-run":
        raise ValueError("Notion client required for writes")
    if mode == "live":
        if status_store is None:
            from .backfill import StatusStore
            source = config.get("notion", {}).get("status_data_source")
            if not source:
                raise ValueError("Live scan requires notion.status_data_source")
            status_store = StatusStore(client, source)
        status_store.preflight()
    engine_config = config.get("ticker_engine", {})
    engine_enabled = mode == "live" and engine_config.get("enabled", False)
    ticker_states, ticker_batches = {}, {}
    receipts = []
    initial_warnings = []
    if engine_enabled:
        from .state_store import TickerStore
        from .state_pipeline import observation_batch, process_ticker
        from .state_engine import policy, acknowledge
        policy(engine_config.get("policy"))
        if ticker_store is None:
            ticker_store = TickerStore(client, engine_config["state_data_source"])
        ticker_store.preflight()
        if "theme_membership" not in config:
            from .state_store import plain
            config = dict(config)
            config["theme_membership"] = {
                plain(row["properties"]["Ticker"]):
                    [v["name"] for v in row["properties"].get("Theme", {}).get("multi_select", [])]
                for row in client.query(config["notion"]["tickers_data_source"],
                                        {"property": "Ticker", "title": {"is_not_empty": True}})}
        if engine_config.get("report_page"):
            from .report_packet import delivery_receipt
            try:
                receipts = delivery_receipt(client, engine_config["report_page"])
            except (ValueError, RuntimeError, OSError) as exc:
                # A reporter formatting error may cause duplicate narration, but
                # must never stop market-data collection or durable state updates.
                initial_warnings.append({"component": "report_receipt",
                                         "kind": "receipt_invalid", "warning": str(exc)})
        for instrument in instruments:
            ticker = instrument.get("notion_ticker", instrument["id"])
            ticker_states[ticker] = ticker_store.load(ticker, now.isoformat())
            ticker_batches[ticker] = {}
    report = {"run_at": now.isoformat(), "mode": mode, "validation": "Unvalidated",
              "status": "running", "streams": [], "events": [], "created": 0, "existing": 0,
              "warnings": initial_warnings, "errors": []}
    frames, live_streams = {}, []
    deep_recovery_budget = 1  # bounded extra provider fetch across the whole run
    version = indicator_version(config["pine_sha256"])
    for instrument in instruments:
        for timeframe in instrument.get("timeframes", config["timeframes"]):
            key = f"{instrument['id']}:{timeframe}"
            ticker = instrument.get("notion_ticker", instrument["id"])
            status_page = previous_through = freshness = recovery = None
            recovery_enabled = bool(mode == 'live' and hasattr(status_store, 'load_recovery')
                                    and recovery_enabled_for(config, instrument, timeframe))
            previous_recovery = {}
            deep_attempt = None
            phase = "status_read"
            try:
                if status_store is not None:
                    status_page, previous_through = status_store.load_live(key)
                    if recovery_enabled:
                        previous_recovery = status_store.load_recovery(status_page)
                    last_freshness = getattr(status_store, 'load_last_freshness', None)
                    calendar_recheck = needs_calendar_recheck(instrument, timeframe,
                        last_freshness(status_page) if last_freshness is not None else {})
                    if (mode == "live" and config.get("schedule_by_close", False)
                            and not scan_due(instrument, timeframe, previous_through, now)
                            and not calendar_recheck):
                        report["streams"].append({"stream": key, "status": "skipped_not_due",
                            "latest_processed_bar": previous_through.isoformat()})
                        continue
                    phase = "status_write"
                    status_store.live_attempt(status_page, pd.Timestamp(datetime.now(timezone.utc)))
                phase = "provider_fetch"
                fetch_started = time.monotonic()
                bars = fetcher(instrument, timeframe, config.get("bars", 5000))
                fetch_seconds = time.monotonic() - fetch_started
                if bars.empty:
                    raise InsufficientHistoryWarning("Provider returned no bars")
                if recovery_enabled and timeframe == '30m' and deep_recovery_budget and has_close_policy(instrument):
                    try:
                        deep_attempt = deep_fetch_request(previous_recovery, bars, instrument,
                            timeframe, pd.Timestamp(datetime.now(timezone.utc)), config.get("bars", 5000),
                            max_bars=config.get("gap_recovery_max_bars", 12000))
                    except (ValueError, RuntimeError, OSError) as exc:
                        report["warnings"].append({"stream":key,"kind":"historical_retry_unavailable",
                                                   "warning":str(exc)[:500]})
                    if deep_attempt:
                        deep_recovery_budget -= 1
                        bars, deep_attempt = deeper_fetch(fetcher, bars, instrument, timeframe,
                            pd.Timestamp(datetime.now(timezone.utc)), deep_attempt, native_fetcher=fetch_worker)
                phase = "bar_validation"
                bars, excluded_open = _exclude_spx_early_close_artifact(bars, instrument, timeframe)
                if excluded_open is not None:
                    report["warnings"].append({
                        "stream": key, "kind": "excluded_post_close_provider_bar",
                        "warning": f"Excluded observed post-close provider bar: {excluded_open}",
                    })
                    if bars.empty:
                        raise InsufficientHistoryWarning("No bars remain after excluding the post-close label")
                fetch_now = pd.Timestamp(datetime.now(timezone.utc))
                close_policy = has_close_policy(instrument)
                future_last = bars.index[-1] > fetch_now
                allowed_preopen_daily = _expected_us_daily_open_candidate(
                    instrument, timeframe, bars.index[-1], fetch_now)
                if future_last and not close_policy and not allowed_preopen_daily:
                    raise ValueError("Provider returned a future bar timestamp")
                confirmation_start = pd.Timestamp(since) if since else bars.index[max(0, len(bars) - 1000)]
                confirmations = confirmation_times(
                    bars, instrument, timeframe, strict_since=confirmation_start
                ) if close_policy else None
                latest_processed = (max((stamp for stamp, close in zip(bars.index, confirmations)
                    if close <= fetch_now), default=pd.NaT) if confirmations is not None else (bars.index[-2] if len(bars) > 1 else pd.NaT))
                if pd.isna(latest_processed):
                    raise InsufficientHistoryWarning("No confirmed bar is currently available")

                phase = "checkpoint_validation"
                if previous_through is not None and not recovery_enabled:
                    if latest_processed < previous_through:
                        raise RuntimeError("Provider history ends before the durable live checkpoint")
                    if previous_through < bars.index[0] or previous_through not in bars.index:
                        raise RuntimeError("Durable live checkpoint is absent from fetched history; gap cannot be ruled out")

                phase = "data_gap"
                if recovery_enabled:
                    freshness, recovery = reconcile(
                        bars.index, instrument, timeframe, fetch_now, latest_processed,
                        previous_through, previous=previous_recovery,
                        enabled=close_policy,
                        bars=bars if config.get("nonblocking_history_replay") else None,
                        fingerprint_limit=config.get("bars",5000))
                    if deep_attempt:
                        recovery["deep_attempt"] = deep_attempt
                    elif previous_recovery.get("deep_attempt"):
                        recovery["deep_attempt"] = previous_recovery["deep_attempt"]
                    if freshness.get("historical_gap"):
                        report["warnings"].append({
                            "stream": key, "kind": "data_gap",
                            "warning": "Historical gap retained; current structure provisional; signal eligibility evaluated independently",
                            "freshness": freshness})
                else:
                    freshness = assess_freshness(
                        bars.index, instrument, timeframe, fetch_now, latest_processed,
                        previous_through=previous_through, enabled=close_policy
                    )
                if freshness["status"] == "interior_gap":
                    if status_store is not None and status_page and hasattr(status_store, 'live_freshness'):
                        status_store.live_freshness(status_page, freshness)
                    raise RuntimeError(gap_error(freshness))

                phase = "calculation"
                compute_started = time.monotonic()
                calculated = calculate(bars)
                dependency_policy = config.get("history_policy") == POLICY
                readiness = dependency_masks(calculated) if dependency_policy else None
                warmup = 0 if dependency_policy else _warmup_for(config, timeframe)
                try:
                    events = [] if freshness.get("historical_gap") else extract_events(bars, calculated, instrument, timeframe, version, fetch_now,
                                            since=since, backfill=historical,
                                            limit=limit if limit is not None else config.get("backfill_limits", {}).get(timeframe, 10),
                                            warmup=warmup, confirmations=confirmations, readiness=readiness)
                except ValueError as exc:
                    if str(exc) == "Insufficient history after warmup and latest-bar exclusion":
                        raise InsufficientHistoryWarning(str(exc)) from None
                    raise
                if recovery is not None and freshness.get("historical_gap") and config.get("nonblocking_signal_recovery"):
                    events, signal_evidence = recovery_events(
                        bars, instrument, timeframe, fetch_now, latest_processed,
                        version, since, previous_recovery, recovery)
                    freshness["signal_quality"] = signal_evidence["quality"]
                    recovery["signal_evidence"] = signal_evidence
                elif recovery is not None and recovery.get("classification_active") and config.get("nonblocking_signal_recovery"):
                    classify_events(events,previous_recovery,recovery)
                history_plan = None
                history_candidates = []
                if recovery is not None and config.get("nonblocking_history_replay"):
                    if recovery.get("classification_active"):
                        history_candidates = queue_historical(events,previous_recovery,recovery)
                        events = [e for e in events if not e.get("backfill")]
                    if recovery.get("pending_replay"):
                        try:
                            history_plan, reason = replay_plan(bars,instrument,timeframe,fetch_now,
                                latest_processed,version,previous_recovery,recovery)
                            if history_plan is None:
                                recovery["replay_status"] = {"complete":False,"reason":reason}
                        except (ValueError,RuntimeError,OSError) as exc:
                            recovery["replay_status"] = {"complete":False,"reason":str(exc)[:500]}
                current_structure = snapshot(bars.loc[latest_processed, "close"], calculated.loc[latest_processed])
                current_structure["freshness"] = freshness
                if recovery is not None:
                    current_structure["recovery"] = recovery
                evidence = (history_evidence(bars, calculated, readiness, latest_processed,
                            config.get("bars", 5000)) if dependency_policy else None)
                if evidence is not None:
                    current_structure["history"] = evidence
                if engine_enabled:
                    ticker_batches[ticker][timeframe] = {
                        "bars": observation_batch(bars, calculated, instrument, timeframe,
                                                  confirmations, fetch_now),
                        "error": freshness["status"] == "stale_tail" or bool(freshness.get("historical_gap")),
                        "structure_allowed": bool(recovery is not None and freshness.get("historical_gap")),
                        "coverage": freshness}
                if not freshness.get("historical_gap"):
                    frames[instrument["id"], timeframe] = bars
                report["events"].extend(events)
                stream = {"stream": key, "status": "fetched_and_computed", "bars": len(bars),
                          "fetch_seconds": round(fetch_seconds, 3),
                          "compute_seconds": round(time.monotonic() - compute_started, 3),
                          "confirmation_policy": policy_id(instrument),
                          "latest_returned_bar": bars.index[-1].isoformat(),
                          "latest_processed_bar": latest_processed.isoformat(),
                          "freshness": freshness, "events": len(events)}
                if evidence is not None:
                    stream["history"] = evidence
                    if not all(evidence["signal_dependencies_ready"].values()):
                        report["warnings"].append({"stream": key, "kind": "signal_history_unready",
                            "warning": "Structure computed; some signal crossing dependencies are not present",
                            "history": evidence})
                if freshness["status"] == "stale_tail":
                    warning = (
                        f"{freshness['missing_count']} expected confirmed bar(s) missing after "
                        f"{freshness['actual_latest']}; expected latest {freshness['expected_latest']}"
                    )
                    report["warnings"].append(
                        {"stream": key, "warning": warning, "kind": "stale_tail",
                         "freshness": freshness}
                    )
                if dependency_policy and since:
                    for signal, first in evidence["first_dependency_ready_bar"].items():
                        if first is None or pd.Timestamp(since) < pd.Timestamp(first):
                            stream.setdefault("signal_coverage_warning", {})[signal] = (
                                "Activation predates observed signal dependencies; no full signal coverage claim")
                if since and pd.Timestamp(since) < bars.index[warmup]:
                    stream["coverage_warning"] = "Activation predates usable fetched history; old gaps cannot be ruled out"
                report["streams"].append(stream)
                if status_store is not None:
                    live_streams.append({"key": key, "page": status_page,
                                         "through": latest_processed, "events": events,
                                         "structure": current_structure,
                                         "instrument":instrument,"timeframe":timeframe,"ticker":ticker,
                                         "history_plan":history_plan,"history_candidates":history_candidates})
            except InsufficientHistoryWarning as exc:
                if engine_enabled:
                    ticker_batches[ticker][timeframe] = {"error": True, "coverage": freshness or {
                        "status":"unverifiable", "checked_at":datetime.now(timezone.utc).isoformat(),
                        "expected_latest":None, "actual_latest":None}}
                warning = {"stream": key, "warning": str(exc), "kind": "insufficient_history"}
                report["warnings"].append(warning)
                report["streams"].append({"stream": key, "status": "skipped_insufficient_history",
                                          "warning": str(exc)})
                if status_store is not None and status_page:
                    try:
                        status_store.live_failure(status_page, "Insufficient History", str(exc),
                                                  pd.Timestamp(datetime.now(timezone.utc)))
                    except (ValueError, RuntimeError, OSError) as status_exc:
                        report["errors"].append({"stream": key, "kind": "status_write", "error": f"Status write failed: {status_exc}"})
            except (ValueError, RuntimeError, OSError) as exc:
                if engine_enabled:
                    ticker_batches[ticker][timeframe] = {"error": True, "coverage": freshness or {
                        "status":"unverifiable", "checked_at":datetime.now(timezone.utc).isoformat(),
                        "expected_latest":None, "actual_latest":None}}
                if str(exc) == "Provider returned a future bar timestamp":
                    warning = {"stream": key, "kind": "future_tail_skipped",
                               "warning": str(exc)}
                    report["warnings"].append(warning)
                    report["streams"].append({"stream": key, "status": "skipped_future_bar",
                                              "warning": str(exc)})
                elif phase == "data_gap":
                    # A proven per-stream hole must freeze that ticker and remain visible,
                    # but it must not make unrelated healthy streams or the whole run red.
                    warning = {"stream": key, "kind": "data_gap", "warning": str(exc)}
                    report["warnings"].append(warning)
                    report["streams"].append({"stream": key, "status": "skipped_data_gap",
                                              "warning": str(exc)})
                    if status_store is not None and status_page:
                        try:
                            status_store.live_failure(status_page, "Fetch Failed", str(exc),
                                                      pd.Timestamp(datetime.now(timezone.utc)))
                        except (ValueError, RuntimeError, OSError) as status_exc:
                            report["errors"].append({"stream": key, "kind": "status_write",
                                                     "error": f"Status write failed: {status_exc}"})
                else:
                    report["errors"].append({"stream": key, "kind": phase, "error": str(exc)})
                    report["streams"].append({"stream": key, "status": "failed"})
                    if status_store is not None and status_page:
                        try:
                            status_store.live_failure(status_page, "Fetch Failed", str(exc),
                                                      pd.Timestamp(datetime.now(timezone.utc)))
                        except (ValueError, RuntimeError, OSError) as status_exc:
                            report["errors"].append({"stream": key, "kind": "status_write", "error": f"Status write failed: {status_exc}"})
    curves = curve_snapshots(frames)
    report["curve_latest"] = {}
    for timeframe, curve in curves.items():
        if not curve.empty:
            row = curve.iloc[-1]
            report["curve_latest"][timeframe] = {"bar_timestamp": curve.index[-1].isoformat(),
                "available_at": row.available_at.isoformat(),
                **{k: float(v) for k, v in row.items() if k != "available_at"}}
    for event in report["events"]:
        attach_curve(event, curves)
    delivery_started = time.monotonic()
    delivery_failed = False
    if status_store is not None:
        for position, item in enumerate(live_streams):
            try:
                for event in item["events"]:
                    created = client.append(event)
                    report["created" if created else "existing"] += 1
                status_store.live_success(item["page"], item["through"],
                                          pd.Timestamp(datetime.now(timezone.utc)),
                                          structure=item["structure"])
            except (ValueError, RuntimeError, OSError) as exc:
                delivery_failed = True
                report["errors"].append({"stream": item["key"], "kind": "event_or_checkpoint_write", "error": str(exc)})
                try:
                    status_store.live_failure(item["page"], "Write Failed", str(exc),
                                              pd.Timestamp(datetime.now(timezone.utc)))
                except (ValueError, RuntimeError, OSError) as status_exc:
                    report["errors"].append({"stream": item["key"], "kind": "status_write",
                                             "error": f"Status write failed: {status_exc}"})
                for skipped in live_streams[position + 1:]:
                    reason = f"Delivery skipped after earlier write failure in {item['key']}"
                    try:
                        status_store.live_failure(skipped["page"], "Write Failed", reason,
                                                  pd.Timestamp(datetime.now(timezone.utc)))
                    except (ValueError, RuntimeError, OSError) as status_exc:
                        report["errors"].append({"stream": skipped["key"], "kind": "status_write",
                                                 "error": f"Status write failed: {status_exc}"})
                break
        # Commit every current structure first. Historical repairs have their
        # own bounded write budget and retry ledger; a failure here cannot
        # roll back the already committed live observations.
        if not delivery_failed and config.get("nonblocking_history_replay"):
            budget = int(config.get("historical_write_budget",50))
            for item in live_streams:
                recovery = item["structure"].get("recovery")
                if recovery is None:
                    continue
                if budget>0 and (item["history_plan"] or item["history_candidates"]):
                    try:
                        at = pd.Timestamp(datetime.now(timezone.utc)).isoformat()
                        plan = item["history_plan"]
                        if plan is not None:
                            result = client.reconcile_history(plan,item["instrument"],item["timeframe"],
                                version,at,max_mutations=budget)
                            budget -= sum(result["counts"].values())
                            finish_replay(recovery,item["structure"]["freshness"],result,at)
                        for event in item["history_candidates"]:
                            if budget<=0:
                                break
                            client.append(event)
                            historical_written(recovery,event["event_id"])
                            budget -= 1
                        status_store.live_success(item["page"],item["through"],
                            pd.Timestamp(datetime.now(timezone.utc)),structure=item["structure"])
                    except (ValueError,RuntimeError,OSError) as exc:
                        report["warnings"].append({"stream":item["key"],"kind":"historical_replay_pending",
                                                   "warning":str(exc)[:500]})
                if engine_enabled:
                    batch = ticker_batches[item["ticker"]][item["timeframe"]]
                    batch["historical_revisions"] = recovery.get("replay_journal",[])
                    batch["error"] = (batch["coverage"]["status"] == "stale_tail" or
                                      bool(batch["coverage"].get("historical_gap")))
    elif client and mode != "dry-run":
        for event in report["events"]:
            try:
                created = client.append(event)
                report["created" if created else "existing"] += 1
            except (ValueError, RuntimeError) as exc:
                delivery_failed = True
                report["errors"].append({"event_id": event["event_id"], "kind": "event_write", "error": str(exc)})
                break
    if engine_enabled:
        report["ticker_engine"] = {"saved": 0, "uncertain": 0, "pending": 0}
        # Raw delivery must complete first. Ticker checkpoints are independent,
        # so a failed state PATCH is replayable from fetched native history.
        if not delivery_failed:
            for ticker, state in ticker_states.items():
                try:
                    # A failed receipt write must not block market-state progression.
                    try:
                        delivered_at = getattr(receipts, 'delivered_at', None)
                        if delivered_at:
                            from .state_engine import stamp
                            if any(item['id'] in receipts and stamp(delivered_at) < stamp(item['at'])
                                   for item in state['pending']):
                                raise ValueError('Receipt predates a pending item')
                        for item in state['pending']:
                            if (item['id'] in receipts and item['kind'] == 'RAW_SIGNAL' and item.get('source_event_id')
                                    and getattr(receipts, 'packet_id', None)):
                                client.mark_reported(item['source_event_id'], receipts.delivered_at,
                                                     receipts.packet_id)
                        state = acknowledge(state, receipts, confirmed_at=now.isoformat())
                    except (ValueError, RuntimeError, OSError) as exc:
                        report['errors'].append({'ticker':ticker, 'kind':'receipt_write', 'error':str(exc)})
                    result = process_ticker(state, ticker_batches[ticker], report["events"],
                                            pd.Timestamp(datetime.now(timezone.utc)).isoformat(),
                                            engine_config.get("policy"))
                    ticker_store.save(ticker, result)
                    ticker_states[ticker] = result
                    report["ticker_engine"]["saved"] += 1
                    report["ticker_engine"]["uncertain"] += bool(result["uncertainty"])
                    report["ticker_engine"]["pending"] += len(result["pending"])
                except (ValueError, RuntimeError, OSError) as exc:
                    report["errors"].append({"ticker": ticker, "kind": "state_write_or_compute", "error": str(exc)})
        if not delivery_failed and engine_config.get("report_page"):
            packet_phase = 'build'
            try:
                from .report_packet import (packet, publish_packet, packet_diagnostics,
                                            PacketBudgetError, PacketSerializationError)
                window = pd.Timedelta(hours=engine_config.get("theme_window_hours", 72))
                # Manual subset scans must not hide unrelated pending events.
                packet_states = [ticker_states.get(ticker) or ticker_store.load(ticker, now.isoformat())
                                 for ticker in ticker_store.rows]
                packet_now = pd.Timestamp(datetime.now(timezone.utc))
                issues = report["errors"] + [w for w in report["warnings"]
                                             if w.get("kind") == "data_gap"]
                operational_errors = [{k: e[k] for k in ("kind", "stream", "ticker") if k in e}
                                      for e in issues]
                unverified = any(stream.get("freshness", {}).get("status") == "unverifiable"
                                 for stream in report["streams"])
                coverage = 'partial' if issues or unverified or any(s['uncertainty'] for s in packet_states) else 'complete'
                data = packet(packet_states, now=packet_now.isoformat(),
                              since=(packet_now - window).isoformat(),
                              membership=config.get("theme_membership"),
                              exposure=config.get("exposure_groups"),
                              operational_errors=operational_errors, coverage=coverage,
                              signal_report=True, instruments=config["instruments"],
                              include_corrections=bool(config.get("historical_correction_reporting")))
                report['packet_diagnostics'] = packet_diagnostics(data)
                packet_phase = 'publish'
                publish_packet(client, engine_config["report_page"], data)
            except (ValueError, RuntimeError, OSError, TypeError, KeyError) as exc:
                diagnostics = report.setdefault('packet_diagnostics', {})
                diagnostics.update(phase=packet_phase, error_type=type(exc).__name__)
                if isinstance(exc, PacketBudgetError):
                    diagnostics.update(exc.diagnostics, code='packet_budget_exceeded')
                elif isinstance(exc, PacketSerializationError):
                    diagnostics['code'] = 'packet_serialization_failed'
                elif getattr(exc, 'http_status', None):
                    diagnostics.update(code='notion_http', http_status=exc.http_status)
                else:
                    diagnostics['code'] = 'packet_build_failed' if packet_phase == 'build' else 'packet_publish_failed'
                report["errors"].append({"component": "report_packet", "kind": "packet_publish", "error": str(exc)})
    if report["errors"]:
        report["status"] = "partial_failure"
    elif report["warnings"]:
        report["status"] = "completed_with_warnings"
    else:
        report["status"] = "completed"
    report["delivery_seconds"] = round(time.monotonic() - delivery_started, 3)
    report["duration_seconds"] = round(time.monotonic() - run_started, 3)
    return report


def main():
    parser = argparse.ArgumentParser(description="Scan native TV bars and append unvalidated Pine events")
    parser.add_argument("--config", default="config/universe.json")
    parser.add_argument("--mode", choices=["dry-run", "live", "backfill"], default="dry-run")
    parser.add_argument("--since", default=os.environ.get("MONITOR_SINCE") or None)
    parser.add_argument("--instruments", help="Comma-separated IDs, e.g. QQQ; omitted scans configured universe")
    parser.add_argument("--limit", type=int, default=None, help="Override configured history limit for every timeframe (per signal)")
    parser.add_argument("--output", default="reports/scan.json")
    args = parser.parse_args()
    try:
        config = json.loads(Path(args.config).read_text())
        client = None
        if args.mode != "dry-run":
            client = Notion(os.environ.get("NOTION_TOKEN"), config["notion"]["events_data_source"],
                            config["notion"]["tickers_data_source"])
        since = args.since or (config.get("monitor_since") if args.mode == "live" else None)
        report = run(config, mode=args.mode, since=since,
                     selected=args.instruments.split(",") if args.instruments else None,
                     limit=args.limit, client=client)
    except (ValueError, RuntimeError, OSError) as exc:
        report = {"status": "failed", "errors": [{"error": str(exc)}]}
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False))
    print(json.dumps({k: v for k, v in report.items() if k != "events"}))
    return 0 if report["status"] in ("completed", "completed_with_warnings") else 2


if __name__ == "__main__":
    raise SystemExit(main())
