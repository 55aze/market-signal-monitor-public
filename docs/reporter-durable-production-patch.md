# Minimal production integration: durable reservations before every response

This patch uses the already merged provider bridge and private Library registry.
It creates no sender, service, credentials, producer state or new schedule. Code
merge alone does not change the hosted task: its owner must install this entry
patch in that same task and verify its actual native/Library access.

## Reproduced cause and fixed behavior

With a valid old receipt and a missing latest_result, legacy `plan` classifies
all uncovered Packet items as new. A synthetic producer Packet containing two
previously emitted dividend events and a genuinely new VIX event therefore
selects all three. The old receipt does not protect the interval between output
and the next acknowledgement. The old incident checkpoint is not a general
memory of every emitted event.

The durable registry already implements the required write-ahead reservation.
This change makes its use explicit at the production entry: `live-plan` and
`live-requirements` require the original native automation read and exact pinned
registry bytes/reference. A failed or absent provider read cannot silently become
null, and a missing registry cannot fall back to legacy selection. A genuinely
successful null-result read is safe after a verified cutover because all new
outputs must already have reserved their IDs in this registry.

Cold replay after reserving the two old events selects only the new VIX event;
old events remain unknown, not acknowledged. Healthy complete provider evidence
confirms the old events normally. Captured results survive pointer replacement,
and a committed acknowledgement with a lost response does not cause another send.
Existing healthy v3 proof parsing remains unchanged and is covered by regression.

## Bootstrap without waiting for another market signal

Use existing `init` when a complete real baseline result is available and its
IDs have already been acknowledged. If a successful native read explicitly has
`latest_result: null`, `init-accounted` provides a narrow alternative. It requires:
a correctly scoped task/conversation, a recorded closed prior run (`completed`
or `no_update`), a fresh fully validated Packet with `remaining == 0`, and every
pending ID already in the actual persisted receipt or the unchanged quarantine.
It rejects any unaccounted ID or truncated/bounded outbox. Independently verify
that no old-format writer is still in flight at cutover; a six-hour schedule is
not that proof.

```sh
python reporter_bridge.py init-accounted \
  --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --packet packet.json --delivered delivered.txt --quarantine quarantine.json \
  --provider-read provider-read.json --now "$NOW" --out registry.json
```

This writes only a local proposed registry. Its baseline_result remains literal
null: no fake provider report is created. The exact original provider read and
validated coverage snapshot are retained with a hash; existing delivered IDs
and quarantine are copied without changing their meaning. Upload/create this
registry once and pin the returned Library ID only after the cutover checks.
Never use bootstrap to replace an existing registry or bypass a failed read.
This route needs no new natural signal, no canary message and no historical ack
write. It does not prove native output delivery; that remains a separate check.

## Exact production prompt replacement

Replace the old task's *selection/output authorization path* with the following
block. Keep all report presentation rules, instruments, schedule, destination,
existing delivered history and all quarantine (including any BTC isolation).
Do not run two writers. Do not merely add this as an optional diagnostic after
calling the old plan; the old direct output path must no longer authorize output.

```text
DURABLE DELIVERY ENTRY — mandatory before every report in this same task.
Reviewed code/pins: <exact reviewed commit; config/reporter-bridge-pins.json>.
Registry Library ID: <actual existing/bootstrap result, pinned once>.
Automation and conversation: retain the task's existing exact IDs.

Use the existing provider bridge workflow with these mandatory entry rules:
1. Read this exact automation through its own native provider path. Save the
   original structured response containing automations[0] and run_details as
   provider-read.json. Do not synthesize an envelope. Obtain the actual current
   run ID and started_at from the authorized run context, cross-checking last_run.
   A failed/inaccessible read, missing latest_result field, current-run/retry
   result, truncated result or wrong conversation is SOURCE_READ_FAILED.
2. Read the full current Packet and Delivered IDs. Read the exact pinned Library
   registry, its current version and backing file metadata; materialize the full
   bytes. Save registry-ref.json using returned library_file_id/file_id/file_name,
   actual current_version_number, measured size_bytes and SHA-256. A Library
   version_id string may be parsed as an integer; never invent a version.
   Do not initialize a new registry or substitute a cached empty file on failure.
3. Call live-requirements, then fetch only the listed immutable evidence. Call
   live-plan using the same exact source inputs. Use its returned selection and
   registry_expected_version. Never fall back to reporter_delivery.py plan when
   this guarded entry fails. A successful explicit latest_result=null does not
   erase reservations or permit re-emission of unknown IDs.
4. Retain the existing merged bridge sequence: CAS-persist captured actual
   provider results before writing an acknowledgement; perform the sole existing
   Delivered IDs union write/readback; refresh inputs and live-plan again.
   Render only selected items. Prepare the immutable evidence and verify its
   uploaded bytes; refresh Packet/receipt/registry immediately before reserve.
   CAS-replace that same registry at its observed version, verify exact readback,
   then pass the actual successful replace response to release. Only release's
   exact response.txt may be emitted by this existing task, once. Do not emit
   before reservation, regenerate a suffix, or introduce a second sender.
5. A conflict requires a fresh read/re-plan, not overwriting or releasing an old
   reservation. An ambiguous CAS result permits no output. Unknown reservations
   are neither Delivered IDs nor retry permission. Unrelated selected new IDs
   continue through this same task; no new signal and no new material issue means
   silence. Historical isolation is preserved, never cleared to drain the queue.
```

Commands, with the actual current execution time (not a scheduled-time guess):

```sh
python reporter_bridge.py live-requirements \
  --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --library-file-id "$REGISTRY_LIBRARY_ID" --registry registry.json --registry-ref registry-ref.json \
  --packet packet.json --delivered delivered.txt --provider-read provider-read.json \
  --run-id "$CURRENT_RUN" --now "$NOW" --out requirements.json

python reporter_bridge.py live-plan \
  --automation-id "$AUTOMATION" --destination "$DESTINATION" \
  --library-file-id "$REGISTRY_LIBRARY_ID" --registry registry.json --registry-ref registry-ref.json \
  --packet packet.json --delivered delivered.txt --provider-read provider-read.json \
  --manifest-dir evidence --run-id "$CURRENT_RUN" --now "$NOW" --out decision.json
```

`registry-ref.json` is a metadata sidecar, not delivery evidence. The live entry
validates actual task/run/conversation binding, registry identity/version/bytes
and the existing registry scope. Subsequent reserve/release and immutable
manifest validation remain the merged implementation. A valid guard response
does not alone authorize output; the pre-output CAS and exact release remain
mandatory. The complete bootstrap/reserve/release commands and safe rollback
are in [the existing bridge workflow](reporter-provider-bridge-prompt.md).

## Persistent state and deployment boundary

The available existing store is private ChatGPT Library. Its
`replace_library_file(expected_current_version=...)` supplies the documented
version guard. The earlier real synthetic probe verified successful version
0→1, rejection of stale expected-version 0, and exact pinned-file readback. A
fresh Dec 2 read still returned version 1 and the same 80-byte synthetic fixture
created Nov 28. This confirms persistence across these Work sessions, not access
from the native production task. Notion has no surfaced equivalent CAS; the
optional Notion journal must not be enabled by assuming six-hour cadence is a lock.

The task owner must verify a readable complete baseline or the strictly accounted
null bootstrap above, acknowledged history, preserved quarantine, no old-format
writer in flight, actual run/result binding, and access to the pinned registry
from the original scheduler. Work does not
bootstrap production around an unknown result or activate anything. No actual
private report values or incident IDs belong in this public repository.

Tests also reject unsafe null bootstrap and preserve explicitly quarantined
unknowns without acknowledgement. Tests use the actual current scanner Packet
builder and invoke `live-plan` in fresh CLI processes. They reproduce the old three-item resend and verify the
new one-item selection, unknown/no-ack behavior, healthy legacy/new proof,
missing/truncated/wrong-scope source, missing/wrong/corrupt store, overwritten
result before/after capture, acknowledgement-response loss and no-new silence.
The existing reporter suite retains its concurrent-CAS and ambiguous-release
checks. These fixtures do not prove hosted output rendering or actual native
provider access; the task owner must verify those capabilities in the authorized
rollout. This change does not authorize an extra production test message.
