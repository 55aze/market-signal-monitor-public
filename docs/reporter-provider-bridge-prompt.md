# Provider-result bridge: candidate production patch and runner

**Not activated by Work.** Use the guarded production entry in
[the deployment patch](reporter-durable-production-patch.md): `live-plan` and
`live-requirements`. Bare `plan`/`requirements` remain offline primitives.
This builds on the merged PR #22 candidate. Do not
activate the earlier handoff-only transport: healthy new reports must be
acknowledged through their actual provider result on a later run.

The unchanged v3 helper remains the legacy parser. The new standard-library
`scripts/reporter_bridge.py` accepts the original provider result object; it
never manufactures a substitute result to get past that parser. The prepared
full evidence is a separately created private Library file. The new result only
needs its exact report body plus one short marker. A private Library registry
reserves IDs before output and captures actual provider results before a Notion
acknowledgement write. Its replace operation always uses the observed version.

## Grounded storage and serialization choice

The surfaced Notion page-create interface has no unique-key or conditional-create
argument. The scanner's existing GitHub Actions workflow does have
`concurrency.group: market-signal-notion-writer` and `cancel-in-progress: false`.
[GitHub's documented guarantee](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)
only covers jobs/workflows in that group; it does not serialize independent
ChatGPT reporter tool calls. Six-hour cadence is not a lock. We therefore do not
activate the Notion journal writer or pretend a Python lock spans hosted runs.

The already available private Library exposes `replace_library_file` with
`expected_current_version`. Its current Library skill explicitly documents
optimistic version conflicts and requires refresh/reapply without dropping the
guard. A synthetic private probe in this Work demonstrated:

1. Initial file creation returned version 0.
2. Replacement with expected version 0 succeeded as version 1.
3. Another replacement with expected version 0 returned `CONFLICT`, reason
   `version_conflict`, observed version 1. The file still contained revision 2,
   not the stale writer's revision 3.
4. Exact current `file_id` materialization returned 80 matching bytes; SHA-256
   `3f166308bd94a35ccc2acb19cb9d323b4da40724f9fa254c0312a398b13ecef3`.
5. Materializing the replaced old backing ID together with the Library ID
   returned a mismatch. We do **not** rely on that historical read path.

Thus each prepared evidence file is create-once and never replaced. Only the
registry changes, retaining every prior reservation/capture, using optimistic
version checks. This uses existing tools and no new service/credentials. Real
simultaneous write safety relies on the tool's documented version check; the
actual probe tested a stale write, while the concurrent race is exercised in a
fixture. No private production report was read or uploaded during that probe.

## Bootstrap, once, from the originating scheduler context

Before changing the existing task, obtain its actual active prompt and current
run state. Verify that no old-v3 run remains in flight during cutover; do not
infer that from elapsed time. Complete any healthy legacy acknowledgement first.
Keep the exact migration quarantine, existing receipt and presentation settings.
If the active provider result is still an unresolved legacy error, resolve it
with the existing incident companion first. Do not initialize a blank registry
around unknown pre-cutover outputs.

Download the reviewed PR commit's four scripts together and verify their raw
SHA-256 pins: `reporter_bridge.py`, `reporter_dispatch.py`,
`reporter_delivery.py`, `reporter_repair_adapter.py`. The latter two retain their
previous bytes/pins. Exact file digests are in `config/reporter-bridge-pins.json`
at the same reviewed commit. `reporter_dispatch.py` is imported for canonical encoding
and stable identity only; its handoff-only mode is not used.

If the native read explicitly returns null after a closed run, the
[accounted-outbox bootstrap](reporter-durable-production-patch.md#bootstrap-without-waiting-for-another-market-signal)
can initialize without inventing prior evidence or waiting for a new signal.
It requires a fresh complete outbox fully covered by receipts/quarantine.
Otherwise run `init` with the actual already-read baseline provider result, valid persisted
receipt, exact quarantine, configured automation/destination and verified current
run ID. The output is a private local file. Upload it once using Library create,
apply returned identity, and pin its actual `library_file_id` in the existing
automation's configuration. Creating the registry does not acknowledge or send
anything. Verify the original scheduler can materialize this same Library file
and perform guarded replacements; do not assume Work access transfers.

## Exact append-only production prompt patch

Append this block to the actual current delivery-v3 task prompt. Replace the
configuration placeholders using real bootstrap/tool results. Retain the rest
of the task, including every presentation correction, exact historical quarantine,
legacy checkpoint pins, schedule, timezone, destination and enabled status.

```text
PROVIDER-RESULT BRIDGE — replaces conflicting delivery-v3 transport only.
Code: <reviewed PR commit and raw SHA-256 pins for the four bridge scripts>.
Private registry: <actual library_file_id created at verified cutover>.
Automation and destination: retain the existing exact configured IDs.

Keep the existing report presentation, signal selection semantics and cadence.
The only Notion write remains Delivered IDs. Additional permitted writes are
private Library evidence files (create once) and this exact private registry
(version-guarded replacement). Never publish private bytes to GitHub or send
fixtures to the production conversation. Do not use handoff-only transport.

1. Read the actual provider result through the configured automation's own
   authorized provider/read path. Keep the original result object unchanged,
   including run_id, created_at, content_text, content_truncated and failure flags.
   Obtain the actual current execution/run ID and start time; never invent them.
   A room message, completed flag or reconstructed object is not a substitute.
   Save the complete original structured peek payload as provider-read.json,
   including its one automations entry and run_details; never rebuild a success
   envelope around a failed read. Extract the original result only for bootstrap.
   Save tool-returned data programmatically, without transcribing report bytes.

2. Read Packet and Delivered IDs completely using existing schema/Markdown
   safeguards. Materialize the pinned registry's current bytes with the current
   Library file/version metadata. Read the Library skill for its current transfer
   and writeback instructions. Never treat a failed/truncated registry read as
   an empty registry. Retain the observed current_version_number for every write.
   Verify registry automation/destination match the configured originals. Save
   registry-ref.json with actual library_file_id, file_id, file_name and
   current_version_number plus measured size_bytes and SHA-256 of these exact
   materialized bytes. Pin the configured Library ID; do not create an empty
   replacement when a read fails.

3. First run reporter_bridge.py live-requirements using the same exact registry,
   Packet, Delivered IDs, original provider result and actual current run/time.
   It performs source validation and returns a download list only, never an ack.
   Materialize only that list: already acknowledged historical batches require
   zero full evidence downloads, even on a cold start. Do not loop over all claims.
   Cache each verified immutable reference for this iteration. Track actual
   full_download_count and full_download_bytes; they must not exceed the returned
   max_full_downloads / max_full_download_bytes. Reuse verified local files when
   re-planning after a write. On a refreshed snapshot, fetch only newly required
   references; duplicate full downloads per immutable file must remain zero.
   Materialize required prepared evidence by each listed claim's exact
   library_file_id + file_id + returned file_name. Do not resolve it by filename
   search or substitute latest. Store locally as <dispatch_id>.json and verify
   its exact recorded byte count and SHA-256. Evidence files are immutable:
   never replace, restore or delete them. The actual provider result supplies
   provenance; a matching local file/hash alone is not delivery proof.

4. Run reporter_bridge.py live-plan against these exact files and actual current
   run/time. Healthy legacy v3 results pass through the unchanged v3 parser.
   New results require the registered run ID, exact full body and final short
   marker to match the separately loaded evidence. A known claim whose evidence
   or body cannot be verified stays unknown. A genuine post-cutover error-only
   result does not block unrelated new IDs. Unbound claims, current-run evidence,
   malformed source envelopes and invalid parent Packet remain fail-closed.

5. If plan.registry_changed, extract registry_candidate programmatically to a
   local file and replace the configured registry using expected_current_version
   from the actual read. Never omit the version guard. A conflict requires a
   fresh read/re-plan preserving all intervening state; do not retry stale bytes.
   Limit to one refreshed retry, then stop this iteration. An ambiguous write
   permits no send. Verify exact candidate bytes by direct materialization and
   SHA after a successful write. Captures retain the original provider results,
   never a locally fabricated result. Persist captures before writing any ack.

6. If ack_receipt is non-null, keep existing JSON/Notion Markdown transport,
   union preservation, full readback and bounded retry rules. Re-read Packet,
   Delivered IDs and registry, then re-plan. On ack write/readback failure, do
   not emit new signals. The actual prior result is already durably captured;
   do not copy compressed recovery evidence into the user error response.

7. If no new report items or new material operational change remain, preserve
   silence. Do not show a zero-signal panel or repeat unchanged quarantine/data
   issues. Unknown reservations are never automatic retry/replay permission.

8. Render exactly the selected items using the current presentation contract.
   Freeze the final report body in body.txt, and verify displayed IDs/values/times.
   Keep full generated inline-view assets in the prepared evidence; a temporary
   HTML path alone is insufficient. Run prepare with the actual run ID to create
   the private manifest file. Upload this file directly from disk using Library
   create; never paste its bytes/base64 through model output. Retain the returned
   immutable Library/backing-file/name IDs, size and locally computed SHA. Read
   those exact bytes back and verify them before proceeding.

9. Re-read current Packet, Delivered IDs and current registry/version immediately
   before reservation. Run reserve using the manifest bytes and verified reference.
   It rejects any ID now covered, quarantined, reserved, changed or absent from
   the current outbox. Replace the registry candidate with the observed version
   guard and verify exact readback. Two writers cannot both overwrite the same
   observed version; on conflict re-plan, never re-emit an existing reservation.

10. Only the direct successful version-guarded replace result plus exact readback
    can pass release. Supply the actual Library write result, expected version,
    exact original/candidate/readback registry files and prepared manifest.
    Output the exact final response file once, including its final short marker.
    Never regenerate the marker or append the old SignalEvidence-v1 compressed
    ledger. A lost/ambiguous reservation response means no output this iteration,
    even if a later read finds the reservation. A new invocation never releases
    an already reserved batch. The next healthy provider result will confirm it
    normally. If provenance is lost, only those IDs stay unknown; no exactly-once
    or zero-loss guarantee is made.
```

## Runner commands and file contracts

All commands require `--automation-id` and `--destination` with the configured
values. Every command requires `--out`; stdout contains only status/path/size/hash,
never private report bytes. `delivered.txt` is persisted plain text after the
known Notion presentation-layer decoding, not a reserialized approximation.
`provider-result.json` is the actual unmodified provider result value.

```sh
python reporter_bridge.py init --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --delivered delivered.txt --quarantine quarantine.json --provider-result provider-result.json \
  --now "$STARTED_AT" --run-id "$CURRENT_RUN" --out registry.json

python reporter_bridge.py live-requirements --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --registry registry.json --registry-ref registry-ref.json --library-file-id "$REGISTRY_LIBRARY_ID" \
  --packet packet.json --delivered delivered.txt --provider-read provider-read.json \
  --now "$NOW" --run-id "$CURRENT_RUN" --out evidence-requirements.json

python reporter_bridge.py live-plan --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --registry registry.json --registry-ref registry-ref.json --library-file-id "$REGISTRY_LIBRARY_ID" \
  --packet packet.json --delivered delivered.txt --provider-read provider-read.json --manifest-dir evidence \
  --now "$NOW" --run-id "$CURRENT_RUN" --out decision.json

python reporter_bridge.py prepare --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --registry registry.json --packet packet.json --decision decision.json \
  --body body.txt --rendered-ids rendered-ids.json --assets assets.json \
  --now "$PREPARED_AT" --run-id "$CURRENT_RUN" --out prepared.json

python reporter_bridge.py reserve --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --registry registry.json --packet packet.json --delivered delivered.txt \
  --manifest prepared.json --manifest-ref manifest-ref.json \
  --now "$RESERVED_AT" --out registry-candidate.json

python reporter_bridge.py release --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --registry registry-before.json --candidate registry-candidate.json --actual registry-readback.json \
  --write-result actual-library-write-result.json --expected-version "$OBSERVED_VERSION" \
  --library-file-id "$REGISTRY_LIBRARY_ID" --manifest prepared.json --out response.txt
```

`manifest-ref.json` contains `library_file_id`, `file_id`, `file_name`, `sha256`,
`size_bytes` from actual upload/local hash verification. `assets.json` is an array
of `{name, content, sha256}` for exact frozen rendered files; SHA covers the UTF-8
content. A plain Markdown fallback can use an empty array. The existing reporter
still verifies actual rendering. `rendered-ids.json` is the complete selected ID
list in parent Packet order, independent of visual sorting.

The candidate registry is not evidence of successful persistence. The release
step requires the actual successful Library replace result and exact readback;
never construct a success object. No runner command sends a message, modifies
an automation, writes Notion or performs an external upload by itself.

## Required scheduler exercise and rollback

Work verified fixture parsing and real synthetic Library version/read operations.
The originating scheduler must still verify its own Library scope, actual provider
result binding, current-run identity, exact final-body preservation and frozen
inline rendering. Bootstrap/cutover also needs a real no-old-run-in-flight check.
Those are entry-point checks, not assumptions proved by fixture tests.

Before activation, leave delivery-v3 unchanged. After activation, rollback must
retain registry reservations: all not-provably-delivered claimed IDs must enter
the old gate's quarantine before returning to old output generation. Do not
clear the 24 historical items, remove evidence files or replay uncertain batches.


## Bounded full-asset reads and isolated replay

`requirements` and `plan` use the same parser. A valid persisted receipt covering
all IDs in a registered run makes its full manifest unnecessary; this fast path
adds no acknowledgement and still validates the original provider source and
stored capture hash. If a receipt loses an ID, the original captured result and
its exact immutable evidence must prove it again. There is no trusted status
shortcut. Uncaptured unknown results have no evidence to fetch and stay reserved.

The measured guard is **zero repeated full downloads per immutable file in an
iteration, and zero historical full-asset downloads for fully acknowledged
claims**. The fixtures cover 100 resolved dispatches: 0 required/read manifests;
remove one delivered ID: exactly 1 required/read manifest and exact receipt
restoration. The registry still grows and is read/validated in full; this guard
bounds asset downloads, not total registry bytes or all execution time.

Run the deterministic CLI replay with:

```sh
PYTHONPATH=tests python -m unittest test_reporter_bridge_replay -v
```

Every report is synthetic and marked `测试，不是真实交易信号`. The eight replay
cases cover exact Unicode/marker bytes, success and quiet repeat, acknowledgement
write committed with response lost, pointer overwritten after/before capture,
output with temporarily missing provider read, two concurrent distinct runs,
pre-write failure/retry, ambiguous reservation response, Unicode normalization
and partial-body damage. Fixture storage/provider records are explicitly labeled
and never claimed as real sends. See [native canary protocol](reporter-native-canary.md)
for the distinct hosted entry-point test and its capability prerequisites.
