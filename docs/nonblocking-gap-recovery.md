# Non-blocking market data recovery and reconciliation

Status: implementation contract; not yet implemented or deployed.
Base: 119294779eb9580e9ff4c222439db61d31aa0e58.

## Goal

Keep current market monitoring useful when a historical expected bar is missing.
Never fabricate OHLCV, silently change instrument identity, or claim continuous
coverage when a gap remains. Later native observations may revise historical
data and derived signals, with traceable revisions and notification corrections.

## Verified failure mode

PR #18 documents missing TVC:DXY 30m opens at 2026-10-25 22:00 and 22:30 UTC.
Current scanner.py raises on interior_gap before calculation; backfill.py uses
Continuous Through for both continuity and progress. notion.py append ignores
an existing Event ID. state_pipeline.py freezes lifecycle on unavailable streams
and requires chronological replay for late dominant signals. Merely removing
the raise is unsafe.

## State contract (per instrument, timeframe, source/session identity)

- expected_through: latest expected *completed* native bar under versioned
  source-specific session calendar; unknown when not established.
- available_through: latest actual validated completed native bar, not a claim
  that all earlier bars exist.
- processed_through: latest durably calculated/published bar, with its quality
  and revision; never advance on an uncommitted write.
- continuous_through: last verified contiguous point from the agreed coverage
  start; never advance across an open or unverified gap.
- gap ledger: durable intervals/expected opens, first and last observed time,
  cause (missing native bar, unverified session, transient fetch, stale tail,
  history out of range, write failure), attempts, evidence, next retry,
  status (open/recovered/calendar-corrected), and resolution revision.
  Bounded display summaries are not the durable ledger.
- structure_quality, signal_quality and lifecycle_quality independently describe
  the published result. A fresh price does not imply fresh or reliable signals.
  Report all relevant timestamps as UTC bar opens and confirmed closes separately.

## Every normal scan

1. Load persisted progress, gap ledger, and previously accepted source revisions.
   Compute the expected grid from verified instrument/session/timeframe calendar.
   Never expect an incomplete bar. Calendar uncertainty stays explicit.
2. Fetch recent native bars and targeted overlapping history as needed; preserve
   real observed bars and source identity. Validate ordering, timestamps, OHLC,
   completion and source. Separate inability to fetch from missing bars in a
   successful response. Never substitute futures/CFD for an index silently.
3. Compare expected and actual, upsert exact gaps, detect changed returned bars
   by canonical value/revision hash, and distinguish interior gaps from stale
   tail. A historical checkpoint outside returned history becomes a coverage
   uncertainty and queued historical retrieval, not an automatic live freeze.
4. Calculate descriptive structure from real data at the latest valid bar. If
   history is incomplete, use a clearly labelled provisional calculation, or
   withhold only the affected metric if its numerical dependency cannot be
   supported. Reinitialize/replay a clean suffix with explicit seed, history
   start and dependency evidence; never insert fabricated bars. EMA seed decay
   is not by itself a proven numerical error bound. Maintain existing indicator
   formula, confirmation rules and TradingView parity status.
5. Signal eligibility is independent: require verified dependencies and
   continuous coverage for the evaluated segment, plus documented numerical
   warm-up/seed sensitivity validation where needed. An uncertain event is not
   a confirmed Bottom/Sell; retain as candidate or suppress, with reason. Resume
   reliable new signals once dependencies are demonstrably satisfied; do not
   wait for an unrelated historical gap to be resolved. Reconstruct lifecycle
   from a verified base or publish provisional/unavailable lifecycle separately,
   rather than freezing descriptive structures or unrelated streams.
6. Persist gap state, output and revisions idempotently before advancing
   processed_through. Leave continuous_through truthful. Retries reconcile
   ambiguous writes and never produce duplicate notifications. Retain serialized
   writer and existing acknowledgement safeguards. A data gap must not be
   classified as provider fetch failure when the fetch succeeded.

## Gap recovery on subsequent scans

- Retry original source with overlap and targeted history/pagination; bound the
  work per scan so historical repair cannot starve current monitoring. Persist
  unresolved intervals even when no longer within the rolling fetch window.
- If native bars arrive, validate and persist them; if source revises existing
  bars, persist the new canonical revision with old evidence. If verified
  provider-specific calendar evidence shows the bars were not expected, record
  the calendar revision and re-evaluate the expected grid. Absence alone does
  not prove a holiday or a different session.
- Recalculate all affected derived values from a valid base before the change
  through the latest bar (recursive EMA and signal dependencies can extend
  beyond the missing interval). Reconcile events and chronological lifecycle:
  unchanged, newly discovered, changed, or invalidated. Canonical current
  history may change; preserve previous revisions and delivery evidence.
- Keep stable logical event IDs and explicit revision IDs/status; never mutate
  Delivered IDs to pretend a previously reported item did not exist. Recovered
  historical events are historical corrections with original confirmation time
  and recovery time, not newly occurring live signals. Retract/correct a
  materially changed already-reported signal once, deduplicated by revision.
  Do not resend unchanged events or old backlog as new.
- Commit reconciliation before marking a gap recovered and advancing contiguous
  coverage. If interrupted, replay safely and retain pending gap state.
- If irrecoverable, retain exact reason/evidence and keep retry eligibility
  according to documented bounded retry policy; current monitoring still runs.
  Do not weaken global session checks or invent a bar to close the ledger.

## Acceptance gates

Use actual captures plus deterministic fault injection, not only synthetic
happy paths. At least:

1. Two old DXY missing opens, otherwise valid current data: latest descriptive
   structure advances with honest quality; continuity remains before the gap;
   reliable subsequent signals resume when dependency evidence permits.
2. Next scan returns the missing bars: recomputation and history revision
   complete, the gap closes only after persistence, continuous coverage advances.
3. Missing history older than the normal fetch window: live continues and
   historical retrieval remains durably queued.
4. Newly missing tail or provider timeout: do not fabricate freshness; retain
   last accepted structure and exact lag, retry next scan.
5. Unconfirmed/future bar excluded; verified holiday/early close is not a gap;
   genuine missing interior bars are never silently waived.
6. Reappearing bar with different OHLC: compare revisions and recompute affected
   indicators/signals/lifecycle; invalidate or revise historical events with
   once-only corrections, even if already reported.
7. Interrupted writes / duplicate scans / out-of-order recovery: no lost gaps,
   no duplicate events or corrections, no uncommitted watermark advance.
8. Independent healthy streams continue; unchanged formula, source identities,
   schedule, activation date and delivery journal. Full regression suite passes.
9. Run the actual five stalled 30m streams with the normal serialized production
   scanner; read back Scan Status and Current Packet with current structure
   timestamps, exact unresolved gaps and signal quality. Verify the next normal
   run continues to advance when new completed bars become available.
   On a closed market, equality with latest expected completed bar is acceptable;
   verify progression at next open separately. No claim of success from code
   changes or unit tests alone.

Rollout: additive schema migration and compatibility with existing readers,
read-only/dry-run replay, isolated tests, then normal serialized production
writer. Do not reset checkpoints or acknowledgement state. No production writes
are authorized by this document itself.
