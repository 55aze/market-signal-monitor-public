# Durable reporter dispatch journal

**Production candidate update:** use the [provider bridge](reporter-provider-bridge-prompt.md).
The handoff-only mode below is an isolated safety primitive, not the proposed
production path. The bridge preserves healthy legacy v3 acknowledgement and
adds normal short-marker/provider-result confirmation with a private Library
CAS registry. No Notion single-writer assumption is needed for that registry.

Implementation is available for isolated verification; **the scheduled ChatGPT
reporter has not been switched to this protocol**. Merging this branch alone does
not deploy a reporter change. Scanner algorithms, pending outbox, receipt
consumption, schedule, destination and report presentation are unchanged.

## Why the previous repairs were not a durable fix

The producer already persists pending events correctly. The reporter has been
using the same generated response as both the human report and the sole durable
copy of compressed delivery evidence. A corrupt suffix therefore destroys its
own recovery input. A later error replaces `latest_result`, so the next run can
lose the original result even though the message still exists. A completed run,
a repaired local payload, or a message found without a verified run association
cannot bridge that evidence gap.

The existing incident companion is retained byte-for-byte. It is useful for an
exact, already-resolved incident; it is not a general send protocol. Its pinned
legacy helper is also unchanged. The files are carried forward from the reporter
branch onto current `main`, without reverting any scanner/session fixes.

## Executable implementation

- `scripts/reporter_dispatch.py`: full Packet validation before suppression,
  stable destination/item-based dispatch identity, immutable prepared body and
  source evidence, attempt journal, receipt validation, safe retry and cold-start
  planning. There is no `latest_result` input.
- `scripts/reporter_dispatch_notion.py`: an opt-in journal adapter for the existing
  Reports data source. It uses its existing `Name`, `Packet`, `Delivered IDs`
  fields on **separate append-only journal rows**. It never patches the current
  Packet/Delivered IDs row or Engine State and introduces no service or secret.
- `tests/test_reporter_dispatch.py`: isolated synthetic transport and Notion API
  fixtures. These fixtures are not a production ChatGPT sender.

The existing pending queue is the only source of candidate events. Stable
`dispatch_id = identity('signal-dispatch-v1', destination, sorted(item_ids))`
does not vary with run ID, generation time or context refresh. Re-preparing the
same events uses the original journal entry; changing event content under an
existing ID fails closed. Each record is chained to its predecessor by SHA-256.
Checksums detect corruption; they do **not** authenticate a provider receipt.

| Persisted state | Meaning | Automatic action |
| --- | --- | --- |
| Prepared / not_sent | No send attempt, or authoritative provider non-delivery | Retry the same dispatch after re-reading current Packet, receipt and quarantine |
| Unknown | Attempt was durably recorded; result is unavailable/unverifiable | Never resend or acknowledge automatically; unrelated new IDs may proceed |
| Partial | A provider established only some item IDs | Acknowledge only the verified subset; remainder stays unknown |
| Delivered | Exact content, item subset, destination, attempt and run binding verified | Preserve proof; suppress duplicate delivery |

A generic exception, timeout, empty search result or `completed` run is never
`not_sent`. A crash after recording the attempt but before the API call is also
unknown. This is intentional: that interval cannot be distinguished from a lost
send response with the available evidence.

## Two transport modes

`Dispatcher.send` accepts a configured adapter. Its `send` / `lookup` must obtain
provider-owned observations containing exact destination, dispatch, attempt,
actual run ID, message ID, source reference, timestamps and complete content.
The code validates all those bindings and the exact content hash. It does not
accept a caller-supplied receipt through the CLI. Returned observations and their
source references are persisted before acknowledgement can be planned.

The current exposed ChatGPT final-response surface has no callable sender or
trusted run-bound lookup in this Work. `ChatGPTFinalResponseTransport` therefore
rejects an API-send attempt before any send. It does not substitute room search
or a locally constructed result for a real provider receipt.

For the minimum conservative integration, `handoff_final_response` durably
records an attempt before returning the exact prepared body to the existing
scheduled reply. That dispatch immediately becomes **unknown**, not delivered.
The next invocation will not return the body again, including after an error
has replaced the latest result. Unknown IDs remain in the producer outbox;
subsequent new IDs are processed independently. No full compressed ledger is
placed in the user report. This mode sacrifices automatic recovery/liveness for
unknown deliveries; it does not provide exactly-once delivery or promise zero
misses. A trusted provider adapter is needed to resolve unknowns automatically.

## Store and concurrency requirements

`SQLiteJournal` uses an atomic transaction and unique record keys. It is a local
fixture/workspace implementation, not a persistent store for disposable hosted
runners. It detects overlapping reservations, including differently sized
batches racing for the same event.

Notion has no unique constraint or compare-and-swap. `NotionJournal.append`
requires a supplied **independently enforced single-writer guard**, re-reads all
records under that guard, validates the chain/reservations, creates once and
verifies exact readback. It never retries an ambiguous create. A subsequent full
query reconciles the stored key. An in-process Python lock only serializes that
process; it must not be presented as a cross-run production lock. Missing guard,
duplicate rows, damaged records or incomplete source reads block dispatch.

The adapter relies on the existing client's complete paginated query contract.
Journal rows must not be edited, deleted, cleaned up or silently skipped. No
migration of the historical quarantine or old delivery ledger is performed.
Full prepared report content must be frozen; an ephemeral HTML path alone cannot
be treated as proof that its contents were actually delivered. Production render
coverage still needs verification through the original inline report entry.

## Verification and rollback

Run the isolated reporter suite:

```sh
python -m unittest discover -s tests -p 'test_reporter*.py' -v
```

The fixture covers stable IDs, provider provenance, overwritten latest results,
success with lost response, no-query unknowns, pre-send failures, authoritative
non-delivery retry, content corruption, duplicate runs, partial delivery,
quarantine preservation, no-new silence, unknown final-response handoff,
write-response loss, atomic overlapping reservations, and cold-process CLI
recovery. No real conversation receives fixture data.

A read-only replay of the production snapshot retained all 24 historical
quarantined items, selected zero new events, produced no acknowledgement and
returned silent. Actual production inspection also found the previously sent
BTC 30m item marked Reported/Surfaced. These observations do not prove a new
report was delivered by the 21:00 run.

Before activation in the originating task:

1. Read and preserve the actual current task prompt, schedule, destination,
   helper/checkpoint pins, historical quarantine and live receipt. This Work's
   automation lookup returned inaccessible; it did not prove task deletion.
2. Integrate the prepared/attempt journal writes and full readback with the
   existing Notion connector or backend client, and verify cross-run writer
   serialization. The supplied API adapter is tested with fixtures; an actual
   production connector write has not been exercised here.
3. Use conservative final-response handoff if provider binding remains absent.
   Keep unknowns separate and never claim confirmed delivery from completion.
   Validate the final original report rendering before releasing its exact body.
4. Keep the existing presentation contract intact. Replace only the legacy
   compressed-evidence/latest-result delivery mechanism. Pin reviewed code.
5. Observe the next ordinary scheduled run and the following acknowledgement
   cycle through the original conversation and source ledger. Do not run a test
   send in that conversation and do not replay historical items.

Before activation, rollback is simply leaving the current task configuration in
place. After activation, preserve every journal row and unknown reservation;
reverting to the old gate without importing those unknown IDs into its quarantine
could replay messages. No rollback deletes journals or clears quarantine.
