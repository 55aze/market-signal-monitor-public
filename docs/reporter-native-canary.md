# Private native canary for the provider-result bridge

This is an execution contract, not a claim that a native canary ran. Never use
production conversations, production Notion records, or the scanner workflow.
The deterministic fixture replay is available now in
`tests/test_reporter_bridge_replay.py`; it exercises the candidate command-line
entry point and explicitly models, rather than impersonates, provider/storage
results. The existing real private Library probe separately demonstrated guarded
replacement and a rejected stale version. Neither proves native task delivery.

## Capability check observed in the repair Work

On 2026-11-29 the exposed `automations.peek` could list records, but querying the
production reporter returned `This task was not found or is not accessible in
the current context`. That is a scope limitation, not proof of deletion. A
read-only query of an already known completed isolated Work task returned
`run_details.last_run: null`, `latest_result: null`, `delivery_status: unknown`.
The existing task was not run or modified.

The available `automations.create` schema has no destination/thread selector,
provider selector, or sandbox flag. Its description does not establish that a
new task is bound to this private Work with the same native delivery provider.
`run_now` only runs an existing enabled task; it cannot establish that missing
scope. The deferred tool inventory has page-attachment/list tools, but no native
sandbox creation or exact historical provider-run read tool. These observations
do not prove that the platform never supports a sandbox; they establish that
this Work has no verified authorized entry point for this test. No task was
created and no canary output was sent.

The missing capabilities are concrete: a native test task demonstrably scoped
to this private Work, its actual execution ID, and its original complete result
object bound to that execution. Parent context must verify these before running
this protocol. A normal Work final reply, a Dot wake, a room-message search, a
completed flag, and a fabricated provider result cannot substitute for them.

## Two measured native runs

Prerequisites, verified before either measured run:

- The scheduler's test task is explicitly bound to the private repair Work,
  not the production conversation or another chat. Retain its actual task ID,
  configured destination and provider/read capability. No notification changes.
- The reviewed commit/pins are downloaded. The native scheduler can access
  create-once private evidence and version-guarded private Library replacements.
- Only a synthetic Packet and synthetic Delivered IDs file exist for this test.
  Use the fixture's `TESTnnn` items and the exact body headed
  `测试，不是真实交易信号`; no actual market records enter the test.
- `init` receives a genuine readable, benign prior provider result for this test
  task and an explicit synthetic established receipt. The synthetic receipt is
  seed state, never evidence of an actual send. If a fresh task has no genuine
  prior provider envelope, a separate silent native bootstrap run is required;
  do not fabricate that envelope or call two measured runs the entire setup.
- Pin the actual private registry/ledger Library IDs and observed versions. No
  overlap with production IDs. Store raw original tool results locally/private,
  programmatically. No public evidence file contains actual provider bytes.

**Run A (one synthetic output).** Obtain the actual current native run ID. Read
synthetic inputs and the private registry with the real tool. Execute requirements,
plan, prepare, immutable evidence create/readback, current registry read, reserve,
version-guarded replacement and exact readback. Give release the original actual
Library replace result, not a made-up success object. Emit response.txt exactly
once, preserving its Unicode bytes and final short marker. Record local hashes,
actual run ID, immutable evidence reference, registry version and returned write
metadata privately. Do not mark it delivered merely because release succeeded.

**Run B (independent cold native execution).** Obtain a different real native run
ID and fetch Run A's original provider result through the same hosted task read
path, before another output can displace it. Verify provider task/destination
scope where the tool supplies it, run_id equals A, created_at is consistent with
A and predates B, content_truncated is false, and failure flags are false. Save
the original object unchanged. Run requirements and read exactly its immutable
manifest reference by file ID, length and hash. Run plan: the exact body/marker
must produce the expected synthetic acknowledgement. CAS-persist capture first,
then CAS-replace the separate private synthetic Delivered IDs file and read it
back. Re-plan from fresh reads: ack_receipt is null, notify is false, unknown_ids
is empty and evidence_read_count is 0. Use the task's documented silent completion
mechanism; do not emit a second synthetic signal. Record a private test receipt
with both actual run IDs, provider-result hash, versions, exact acknowledged ID
set, output count and every verification outcome. Parent reads that receipt.

Pass only when native result provenance, exact bytes, shared private storage and
one actual output across two executions are independently observed. A null or
truncated provider read is an inconclusive entry-point result, not a pass. Do
not create a replacement successful object. Keep uncertain reservations and
stop this synthetic test; do not route it through production to obtain evidence.

## Smallest credible alternative and merge boundary

Until the native capability is available, run the isolated CLI replay now and
retain the real Library guarded-write probe as separate evidence. It tests all
failure branches deterministically without awaiting market signals. Parent can
use the above two-run protocol as soon as it has a verified private native task
binding and result read path; no production prompt change is necessary for that
probe. Do not create a second production sender or a new external store.

Code merge and production activation are separate. This PR adds an opt-in runner,
fixtures and a candidate prompt; it does not edit the active automation or the
scanner's entry point. A passing reviewed commit can be merged without enabling
it. Production cutover still requires a trustworthy baseline, no old-format run
in flight, actual current-run/provider access and native Library scope. A quiet
production round with a null latest_result does not verify any of those delivery
requirements. Keep v3 active until the real entry-point prerequisites are proved.
