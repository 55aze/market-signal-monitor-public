# Reporter repair companion

This standard-library companion leaves `reporter_delivery.py` unchanged. It provides a narrowly scoped, post-repair escape from an **exactly identified old error result**, plus a verifier for the actual composed final machine suffix. It does not write Notion, modify an automation, generate acknowledgement receipts, or authorize re-delivery.

## Normal path and failure boundary

`plan` first passes the actual, unchanged `latest_result` to the pinned helper. If that succeeds, its result is returned unchanged and the optional checkpoint is **not read**. A missing, malformed or irrelevant checkpoint therefore cannot block a healthy normal report.

Only `EVIDENCE_READ_FAILED` can enter the exception path. That path requires all of:

1. An independently pinned canonical hash of the complete private checkpoint.
2. An exact allowlist match for the complete observed error result, including content and provenance.
3. An immutable captured original result whose complete canonical hash matches the checkpoint.
4. The recorded one-symbol Base64 correction at its exact offset, recovering evidence that passes the original received SHA-256, zlib integrity, and unchanged helper `unseal` checks.
5. Prior-result time checks and current-run/retry exclusion for both observed and original results.
6. Every recovered prior event ID already covered by a valid persisted receipt object. A locally generated file, an unpersisted repair, or a legacy ID list is insufficient.

Only then does the companion explicitly treat that resolved error as containing no new claim and invoke the unchanged helper against the persisted ledger. It preserves configured and recovered quarantine. The returned plan includes `recovery_audit`; its `ack_receipt` must remain null. Any unknown error, changed provenance, incomplete persisted coverage or failed integrity check stays blocked.

The checkpoint is private incident data. Do not commit it, original reports, actual signal values, or actual result identifiers to a public repository. A recovery witness must be established separately before a checkpoint is approved; this adapter does not search for corrections or perform the initial acknowledgement repair.

## Three different hashes

| Pin | Definition |
| --- | --- |
| Helper SHA-256 | Raw bytes of `reporter_delivery.py`; the approved value is enforced in the companion |
| Companion SHA-256 | Raw bytes of `reporter_repair_adapter.py`; verify against the task's approved pin before execution |
| Checkpoint/result canonical SHA-256 | `SHA256(json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':')).encode('utf-8'))` |

`--checkpoint-sha256` expects the **canonical checkpoint object hash**, not the raw checkpoint file hash. JSON indentation and object-key order may change file bytes without changing this hash; changing any result value, including `content_text` or provenance, changes the canonical hash. Use the helper's strict JSON loader so duplicate keys are rejected.

The checkpoint has these fields:

- `schema_version`: integer `1`.
- `original_result`: the full immutable actual captured result object.
- `original_result_sha256`: canonical hash of that entire object.
- `known_result_sha256`: nonempty array of independently reviewed whole-result canonical hashes for the exact resolved blocking outputs.
- `repair`: `base64_offset` (zero-based integer), `from` and `to` (different single Base64 symbols), and `evidence_sha256` (the original received semantic digest).

Do not broaden the known-result allowlist automatically. It is not a substring or error-message whitelist.

## Invocation

From a repository with the helper and companion in `scripts/`:

```sh
python3 scripts/reporter_repair_adapter.py plan \
  --helper scripts/reporter_delivery.py \
  --packet packet.json --delivered delivered.txt \
  --latest-result latest-result.json --quarantine quarantine.json \
  --checkpoint private-checkpoint.json \
  --checkpoint-sha256 CANONICAL_CHECKPOINT_SHA \
  --current-run-id VERIFIED_CURRENT_RUN_ID \
  --now TIMEZONE_AWARE_NOW --out plan.json
```

Omit `--current-run-id` only when no current run ID can genuinely be verified; never invent one. The original result must still predate the actual execution time.

After rendering and checking every displayed event, validate the **actually composed final response**, not merely an earlier generated suffix:

```sh
python3 scripts/reporter_repair_adapter.py check-output \
  --helper scripts/reporter_delivery.py \
  --response composed-final.md --packet packet.json \
  --ids displayed-ids.json --quarantine carried-quarantine.json \
  --now TIMEZONE_AWARE_NOW
```

`check-output` requires a final `核验记录（机器用）` label followed by one `text` fence containing exactly the full SignalEvidence and Receipt lines. It rejects indentation, extra machine lines, conflicting acknowledgement-recovery evidence, trailing prose, altered parent delivery data, different displayed IDs/events, or different quarantine. No optional checkpoint is read by this command.

Its `semantic_sha256` identifies the decoded manifest; `response_sha256` identifies the exact composed response text. This verifies machine evidence and wrapping, **not visual table completeness, actual delivery, or whether the user read the report**. Rendering checks remain separate. Preserve the validated response text verbatim when handing it off; the next actually retrieved result remains the source of truth for acknowledgement.

## Tests

Tests use synthetic events and provenance only. In a repository layout with `tests/test_reporter_repair_adapter.py` and `scripts/reporter_delivery.py`:

```sh
python3 -m unittest discover -s tests -p 'test_reporter_repair_adapter.py' -v
```

For an isolated directory, set `REPORTER_HELPER` to the actual hash-verified helper path:

```sh
REPORTER_HELPER=../pinned/reporter_delivery.py python3 -m unittest -v test_reporter_repair_adapter.py
```

The companion import works for both repository `scripts/` and an adjacent local companion. Tests cover normal-path independence from unreadable checkpoints, exact incident resolution, unknown/current results, immutable provenance, incomplete ledger coverage, damaged evidence, strict final suffix layout, conflicting recovery markers, and helper integrity.
