#!/usr/bin/env python3
"""Narrow resolved-incident adapter; never writes receipts or changes the pinned gate."""
from __future__ import annotations

import argparse
import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import sys
import types
import zlib

HELPER_SHA256 = "3bf2bfcc6f69e2f454385918d952873ed70a08f033932f6775a446d6bc66cbe3"
HEX = re.compile(r"[0-9a-f]{64}\Z")
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def canonical_sha256(value):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False,
                     sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_helper(path):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != HELPER_SHA256:
        raise ValueError("READ_FAILED: pinned helper SHA256 mismatch")
    module = types.ModuleType("verified_reporter_delivery")
    module.__file__ = str(path)
    exec(compile(raw, str(path), "exec"), module.__dict__)
    return module


def require_prior(helper, result, now, current_run_id):
    check = lambda ok, why: helper.require(ok, why, "EVIDENCE_READ_FAILED")
    check(isinstance(result, dict), "original/observed result must be an object")
    check(result.get("content_truncated") is False, "result is truncated")
    check(isinstance(result.get("run_id"), str) and bool(result["run_id"]), "missing run ID")
    check(result["run_id"] != current_run_id, "current run or retry cannot be resolved")
    check(helper.instant(result.get("created_at")) < helper.instant(now), "result is not prior")
    content = result.get("content_text")
    check(isinstance(content, str) and len(content.encode("utf-8")) <= helper.MAX_RESULT_BYTES,
          "result content is unreadable/oversized")


def recover_committed_evidence(helper, checkpoint, now, current_run_id):
    """Validate an explicitly recorded correction; never alter original result/provenance."""
    check = lambda ok, why: helper.require(ok, why, "EVIDENCE_READ_FAILED")
    original = checkpoint.get("original_result")
    require_prior(helper, original, now, current_run_id)
    check(canonical_sha256(original) == checkpoint.get("original_result_sha256"),
          "original result/provenance hash mismatch")
    repair = checkpoint.get("repair")
    check(isinstance(repair, dict), "missing fixed correction witness")
    offset, before, after = (repair.get(k) for k in ("base64_offset", "from", "to"))
    check(type(offset) is int and offset >= 0, "invalid correction offset")
    check(isinstance(before, str) and len(before) == 1 and before in ALPHABET and
          isinstance(after, str) and len(after) == 1 and after in ALPHABET and before != after,
          "correction must replace exactly one Base64 symbol")
    lines = original["content_text"].splitlines(keepends=True)
    indices = [i for i, line in enumerate(lines) if line.startswith(helper.MARKER)]
    check(len(indices) == 1, "one original evidence line required")
    index = indices[0]
    bare = lines[index].rstrip("\r\n")
    payload = bare[len(helper.MARKER):].split(":", 1)
    check(len(payload) == 2, "invalid original evidence line")
    digest, encoded = payload
    check(HEX.fullmatch(digest) is not None and digest == repair.get("evidence_sha256"),
          "original evidence digest changed")
    check(len(encoded) <= helper.MAX_EVIDENCE_BYTES * 2 and offset < len(encoded),
          "correction offset/size out of bounds")
    check(encoded[offset] == before, "original symbol differs from fixed witness")
    # Require an actually broken source; this is not a general alternate-result path.
    try:
        helper.unseal(original["content_text"], now)
    except helper.GateError:
        pass
    else:
        check(False, "original evidence is already valid; repair path not applicable")
    corrected = encoded[:offset] + after + encoded[offset + 1:]
    ending = lines[index][len(bare):]
    lines[index] = helper.MARKER + digest + ":" + corrected + ending
    derived_content = "".join(lines)
    evidence = helper.unseal(derived_content, now)
    check(helper.instant(evidence["prepared_at"]) <= helper.instant(original["created_at"]),
          "recovered preparation is newer than original result")
    return evidence, digest


def guarded_plan(helper, packet, delivered, latest_result, quarantine, now, *,
                 current_run_id=None, checkpoint=None, checkpoint_sha256=None,
                 checkpoint_loader=None):
    """Normal pinned plan first; only an exact, already-acknowledged incident can resolve."""
    try:
        return helper.plan(packet, delivered, now, latest_result=latest_result,
                           current_run_id=current_run_id, quarantine=quarantine)
    except helper.GateError as failure:
        if failure.code != "EVIDENCE_READ_FAILED":
            raise
        if checkpoint is None and checkpoint_loader is not None:
            checkpoint = checkpoint_loader()
        if checkpoint is None:
            raise
    check = lambda ok, why: helper.require(ok, why, "EVIDENCE_READ_FAILED")
    check(isinstance(checkpoint, dict) and type(checkpoint.get("schema_version")) is int
          and checkpoint["schema_version"] == 1, "unsupported recovery checkpoint")
    check(isinstance(checkpoint_sha256, str) and HEX.fullmatch(checkpoint_sha256) is not None
          and canonical_sha256(checkpoint) == checkpoint_sha256,
          "independently pinned checkpoint SHA256 mismatch")
    require_prior(helper, latest_result, now, current_run_id)
    known = checkpoint.get("known_result_sha256")
    check(isinstance(known, list) and bool(known) and
          all(isinstance(x, str) and HEX.fullmatch(x) for x in known) and
          len(known) == len(set(known)), "invalid known-result allowlist")
    observed_hash = canonical_sha256(latest_result)
    check(observed_hash in known, "observed failure/provenance is not this fixed incident")
    content = latest_result["content_text"]
    check("EVIDENCE_READ_FAILED" in content and helper.MARKER not in content and
          helper.RECOVERY not in content and helper.extract_legacy_receipt(content) is None,
          "resolved error cannot contain an ignored delivery claim")
    evidence, digest = recover_committed_evidence(helper, checkpoint, now, current_run_id)
    persisted = helper.persisted_receipt(delivered, now)
    check(persisted is not None and persisted.get("legacy") is not True,
          "verified persisted receipt object required before resolving error")
    check(set(evidence["receipt"]["item_ids"]).issubset(set(persisted["item_ids"])),
          "recovered prior IDs are not fully persisted; manual repair still required")
    combined = deepcopy(quarantine) + deepcopy(evidence["quarantine_receipts"])
    # The actual latest_result remains immutable. Its exact known error has no NEW claim;
    # all recovered claims are already persisted, so the gate uses the persisted ledger.
    result = helper.plan(packet, delivered, now, latest_result=None,
                         current_run_id=current_run_id, quarantine=combined)
    check(result["ack_receipt"] is None, "resolved-error path must not acknowledge anything")
    result["recovery_audit"] = {
        "mode": "resolved_prior_error_no_new_claim",
        "actual_result_sha256": observed_hash,
        "actual_result_run_id": latest_result["run_id"],
        "original_result_sha256": checkpoint["original_result_sha256"],
        "original_result_run_id": checkpoint["original_result"]["run_id"],
        "original_evidence_sha256": digest,
        "persisted_recovered_count": len(evidence["receipt"]["item_ids"]),
        "checkpoint_sha256": checkpoint_sha256,
    }
    return result


def check_output(helper, response, packet, ids, quarantine, now):
    """Check the ACTUAL composed suffix, not an earlier generated file or visual rendering."""
    helper.validate_packet(packet, now)
    helper.item_ids(ids, nonempty=True)
    helper.require([x for x in packet["acknowledgement_ids"] if x in set(ids)] == ids,
                   "displayed IDs are not the exact parent-order subset")
    match = re.search(r"(?:^|\n)核验记录（机器用）\n\n?```text\n"
                      r"(SignalEvidence-v1: [^\r\n]+)\n(Receipt: [^\r\n]+)\n```\n?\Z", response)
    helper.require(match is not None, "exact two-line fenced machine suffix must end response")
    helper.require(response.count(helper.MARKER) == 1 and response.count(helper.RECEIPT) == 1,
                   "machine evidence must not be repeated outside the suffix")
    helper.require(helper.RECOVERY not in response,
                   "new-report response cannot also contain acknowledgement recovery evidence")
    evidence = helper.unseal(response, now)
    expected_items = [x for x in packet["report_items"] if x["id"] in set(ids)]
    expected_quarantine = [helper.visible_receipt(x) for x in quarantine]
    helper.require(evidence["receipt"] == helper.make_receipt(ids) and
                   evidence["report_items"] == expected_items and
                   evidence["quarantine_receipts"] == expected_quarantine,
                   "composed evidence differs from displayed events/quarantine")
    digest, encoded = match.group(1)[len(helper.MARKER):].split(":", 1)
    # unseal has already applied bounded decompression, SHA, schema and receipt checks.
    raw = zlib.decompress(base64.b64decode(encoded, validate=True))
    manifest = helper.loads(raw.decode("utf-8"))
    expected_parent = {key: packet[key] for key in helper.DELIVERY_KEYS}
    helper.require(manifest["source_packet"] == expected_parent,
                   "composed evidence changed validated parent Packet")
    return {"status": "VERIFIED", "semantic_sha256": digest,
            "response_sha256": hashlib.sha256(response.encode("utf-8")).hexdigest(),
            "event_count": len(expected_items), "quarantine_receipt_count": len(quarantine)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "check-output"))
    for name in ("helper", "packet", "delivered", "latest-result", "checkpoint",
                 "quarantine", "response", "ids", "out"):
        parser.add_argument("--" + name, type=Path, required=name in ("helper", "packet"))
    parser.add_argument("--checkpoint-sha256")
    parser.add_argument("--current-run-id")
    parser.add_argument("--now", required=True)
    args = parser.parse_args()
    try:
        helper = load_helper(args.helper)
        def read(path, plain=False):
            helper.require(path is not None, "missing CLI input")
            value = path.read_bytes().decode("utf-8")
            return value if plain else helper.loads(value)
        packet = read(args.packet)
        quarantine = read(args.quarantine) if args.quarantine else []
        if args.command == "plan":
            result = guarded_plan(helper, packet, read(args.delivered, True),
                                  read(args.latest_result), quarantine, args.now,
                                  current_run_id=args.current_run_id,
                                  checkpoint_loader=(lambda: read(args.checkpoint)) if args.checkpoint else None,
                                  checkpoint_sha256=args.checkpoint_sha256)
        else:
            result = check_output(helper, read(args.response, True), packet,
                                  read(args.ids), quarantine, args.now)
        output = helper.compact(result) + "\n"
        if args.out:
            args.out.write_text(output, encoding="utf-8")
        else:
            print(output, end="")
        return 0
    except (ValueError, OSError, UnicodeError, TypeError, KeyError) as exc:
        print(json.dumps({"status": getattr(exc, "code", "READ_FAILED"),
                          "detail": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
