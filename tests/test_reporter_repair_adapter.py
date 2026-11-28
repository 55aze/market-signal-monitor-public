"""Synthetic-only regressions for the narrow repair companion."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import reporter_repair_adapter as adapter


class RepairAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        default = Path(__file__).resolve().parents[1] / "scripts" / "reporter_delivery.py"
        cls.helper_path = Path(os.environ.get("REPORTER_HELPER", default)).resolve()
        cls.helper = adapter.load_helper(cls.helper_path)

    def setUp(self):
        h = self.helper
        self.now = "2026-01-02T10:30:00+00:00"
        self.prepared = "2026-01-02T10:00:00+00:00"
        self.current_run = "synthetic-current-run"
        self.ids = [h.identity("synthetic-event", i) for i in range(3)]
        self.packet = {"version": 2, "presentation": "signals-and-current-structure-v1",
                       "as_of": "2026-01-02T09:55:00+00:00",
                       "packet_id": h.identity("packet", sorted(self.ids)),
                       "batch": {"total_pending": 3, "included": 3,
                                 "remaining": 0, "order": "oldest_first"},
                       "report_items": [], "acknowledgement_ids": self.ids[:]}
        self.packet["packet_end"] = self.packet["packet_id"]
        for i, item_id in enumerate(self.ids):
            item = {"id": item_id, "kind": "RAW_SIGNAL", "ticker": "SYNTH_" + str(i),
                    "origin_tf": "4H", "signal": "Bottom", "price": 100 + i,
                    "value_unit": "Price", "bar_at": "2026-01-02T04:00:00+00:00",
                    "confirmed_at": "2026-01-02T08:00:00+00:00", "market_timezone": "UTC"}
            item["line"] = (f"{item['ticker']} · 4H Bottom · {item['price']} Price · "
                            f"bar_at={item['bar_at']} · confirmed_at={item['confirmed_at']}")
            self.packet["report_items"].append(item)
        self.carried = [h.make_receipt([self.ids[2]])]
        self.configured = [h.make_receipt([h.identity("synthetic-quarantine", 9)])]
        suffix = h.seal(self.packet, [self.ids[0]], self.prepared, quarantine=self.carried)
        self.response = "新信号（1）\n\nSynthetic visible event\n\n核验记录（机器用）\n\n```text\n" + suffix + "\n```\n"
        self.original = {"run_id": "synthetic-original-run", "created_at": "2026-01-02T10:01:00+00:00",
                         "scheduled_for": "2026-01-02T10:00:00+00:00", "completed_at": "2026-01-02T10:01:01+00:00",
                         "content_text": self.response, "content_truncated": False,
                         "is_failure_message": False, "requires_user_action": False,
                         "chat_ref": {"id": "synthetic-chat", "type": "chatgpt"}}
        line = suffix.splitlines()[0]
        digest, encoded = line[len(h.MARKER):].split(":", 1)
        offset = 31
        correct = encoded[offset]
        wrong = "A" if correct != "A" else "B"
        corrupt_line = h.MARKER + digest + ":" + encoded[:offset] + wrong + encoded[offset + 1:]
        self.original["content_text"] = self.response.replace(line, corrupt_line)
        self.latest = {"run_id": "synthetic-error-run", "created_at": "2026-01-02T10:10:00+00:00",
                       "scheduled_for": "2026-01-02T10:05:00+00:00", "completed_at": "2026-01-02T10:10:01+00:00",
                       "content_text": "EVIDENCE_READ_FAILED: synthetic damaged prior proof",
                       "content_truncated": False, "is_failure_message": False,
                       "requires_user_action": True, "chat_ref": {"id": "synthetic-chat", "type": "chatgpt"}}
        self.checkpoint = {"schema_version": 1, "original_result": deepcopy(self.original),
                           "original_result_sha256": adapter.canonical_sha256(self.original),
                           "known_result_sha256": [adapter.canonical_sha256(self.latest)],
                           "repair": {"base64_offset": offset, "from": wrong, "to": correct,
                                      "evidence_sha256": digest}}
        self.checkpoint_hash = adapter.canonical_sha256(self.checkpoint)
        self.persisted = {**h.make_receipt([self.ids[0], h.identity("synthetic-old", 7)]),
                          "delivered_at": None, "delivery_evidence": "prior_complete_report"}
        self.delivered = h.compact(self.persisted)

    def run_plan(self, **changes):
        args = {"helper": self.helper, "packet": self.packet, "delivered": self.delivered,
                "latest_result": self.latest, "quarantine": self.configured, "now": self.now,
                "current_run_id": self.current_run, "checkpoint": self.checkpoint,
                "checkpoint_sha256": self.checkpoint_hash}
        args.update(changes)
        return adapter.guarded_plan(**args)

    def assert_gate(self, **changes):
        with self.assertRaises(self.helper.GateError):
            self.run_plan(**changes)

    def repin(self):
        self.checkpoint_hash = adapter.canonical_sha256(self.checkpoint)

    def test_exact_resolved_error_uses_ledger_no_ack_and_retains_quarantine(self):
        original_inputs = deepcopy((self.packet, self.latest, self.checkpoint, self.configured))
        out = self.run_plan()
        self.assertEqual(out["status"], "READY")
        self.assertIsNone(out["ack_receipt"])
        self.assertEqual([i["id"] for i in out["report_items"]], [self.ids[1]])
        self.assertEqual(out["unconfirmed_ids"], [self.ids[2]])
        self.assertEqual(out["quarantine_receipts"], self.configured + self.carried)
        self.assertEqual(out["recovery_audit"]["actual_result_sha256"], adapter.canonical_sha256(self.latest))
        self.assertEqual(original_inputs, (self.packet, self.latest, self.checkpoint, self.configured))

    def test_normal_valid_result_is_identical_to_pinned_path(self):
        prior = deepcopy(self.original)
        prior["content_text"] = self.response
        expected = self.helper.plan(self.packet, self.delivered, self.now, latest_result=prior,
                                    current_run_id=self.current_run, quarantine=self.configured)
        self.assertEqual(self.run_plan(latest_result=prior, checkpoint=None), expected)

    def test_no_claim_result_does_not_need_checkpoint(self):
        prior = deepcopy(self.latest)
        prior["content_text"] = "No newly reportable event."
        expected = self.helper.plan(self.packet, self.delivered, self.now, latest_result=prior,
                                    current_run_id=self.current_run, quarantine=self.configured)
        self.assertEqual(self.run_plan(latest_result=prior, checkpoint=None), expected)

    def test_normal_delegate_never_calls_checkpoint_loader(self):
        prior = deepcopy(self.original)
        prior["content_text"] = self.response
        def fail_if_called():
            raise AssertionError("normal path must not load optional repair metadata")
        out = self.run_plan(latest_result=prior, checkpoint=None, checkpoint_loader=fail_if_called)
        self.assertNotIn("recovery_audit", out)

    def test_canonical_checkpoint_hash_is_not_file_hash(self):
        compact = json.dumps(self.checkpoint, ensure_ascii=False, separators=(",", ":"))
        pretty = json.dumps(self.checkpoint, ensure_ascii=True, indent=2) + "\n"
        self.assertNotEqual(hashlib.sha256(compact.encode()).hexdigest(),
                            hashlib.sha256(pretty.encode()).hexdigest())
        self.assertEqual(adapter.canonical_sha256(json.loads(compact)),
                         adapter.canonical_sha256(json.loads(pretty)))

    def test_source_damaged_and_existing_gate_rejects(self):
        with self.assertRaises(self.helper.GateError):
            self.helper.read_prior_result(self.original, self.now)

    def test_missing_checkpoint_or_independent_pin_rejects(self):
        self.assert_gate(checkpoint=None)
        self.assert_gate(checkpoint_sha256=None)
        self.assert_gate(checkpoint_sha256="0" * 64)

    def test_any_unknown_latest_content_or_provenance_rejects(self):
        for key, value in (("content_text", "EVIDENCE_READ_FAILED: a different issue"),
                           ("run_id", "another-run"), ("created_at", "2026-01-02T10:11:00+00:00"),
                           ("chat_ref", {"id": "another-chat", "type": "chatgpt"})):
            with self.subTest(key=key):
                prior = deepcopy(self.latest)
                prior[key] = value
                self.assert_gate(latest_result=prior)

    def test_known_current_run_and_original_retry_reject(self):
        self.assert_gate(current_run_id=self.latest["run_id"])
        self.assert_gate(current_run_id=self.original["run_id"])

    def test_original_provenance_hash_mismatch_rejects(self):
        self.checkpoint["original_result"]["run_id"] = "invented-source-run"
        self.repin()
        self.assert_gate()

    def test_actual_or_original_truncation_rejects_even_if_checkpoint_pinned(self):
        self.latest["content_truncated"] = True
        self.checkpoint["known_result_sha256"] = [adapter.canonical_sha256(self.latest)]
        self.repin()
        self.assert_gate()
        self.latest["content_truncated"] = False
        self.checkpoint["known_result_sha256"] = [adapter.canonical_sha256(self.latest)]
        self.checkpoint["original_result"]["content_truncated"] = True
        self.checkpoint["original_result_sha256"] = adapter.canonical_sha256(self.checkpoint["original_result"])
        self.repin()
        self.assert_gate()

    def test_original_or_observed_not_prior_rejects(self):
        self.assert_gate(now=self.latest["created_at"])
        self.checkpoint["original_result"]["created_at"] = self.now
        self.checkpoint["original_result_sha256"] = adapter.canonical_sha256(self.checkpoint["original_result"])
        self.repin()
        self.assert_gate()

    def test_wrong_correction_or_digest_rejects(self):
        for field, value in (("base64_offset", 30), ("from", "?"), ("to", "?"),
                             ("evidence_sha256", "0" * 64)):
            checkpoint = deepcopy(self.checkpoint)
            checkpoint["repair"][field] = value
            with self.subTest(field=field):
                self.assert_gate(checkpoint=checkpoint,
                                 checkpoint_sha256=adapter.canonical_sha256(checkpoint))

    def test_second_corruption_cannot_be_silently_repaired(self):
        checkpoint = deepcopy(self.checkpoint)
        text = checkpoint["original_result"]["content_text"]
        marker_start = text.index(self.helper.MARKER) + len(self.helper.MARKER) + 65
        pos = marker_start + 70
        checkpoint["original_result"]["content_text"] = text[:pos] + ("A" if text[pos] != "A" else "B") + text[pos + 1:]
        checkpoint["original_result_sha256"] = adapter.canonical_sha256(checkpoint["original_result"])
        self.assert_gate(checkpoint=checkpoint, checkpoint_sha256=adapter.canonical_sha256(checkpoint))

    def test_unpersisted_missing_or_legacy_receipt_cannot_resolve(self):
        self.assert_gate(delivered="")
        self.assert_gate(delivered=self.helper.compact([self.ids[0]]))
        receipt = {**self.helper.make_receipt([self.ids[1]]), "delivered_at": None,
                   "delivery_evidence": "prior_complete_report"}
        self.assert_gate(delivered=self.helper.compact(receipt))

    def test_malformed_persisted_receipt_cannot_fallback(self):
        with self.assertRaises(self.helper.GateError) as cm:
            self.run_plan(delivered="not json or valid legacy IDs")
        self.assertEqual(cm.exception.code, "RECEIPT_READ_FAILED")

    def test_claim_in_known_error_is_not_ignored(self):
        self.latest["content_text"] += "\nReceipt: " + self.helper.compact(self.helper.make_receipt([self.ids[1]]))
        self.checkpoint["known_result_sha256"] = [adapter.canonical_sha256(self.latest)]
        self.repin()
        # Pinned helper treats a valid visible Receipt as unconfirmed before its error guard.
        out = self.run_plan()
        self.assertNotIn("recovery_audit", out)
        self.assertIn(self.ids[1], out["unconfirmed_ids"])

    def test_already_valid_original_is_not_a_recovery_source(self):
        self.checkpoint["original_result"]["content_text"] = self.response
        self.checkpoint["original_result_sha256"] = adapter.canonical_sha256(self.checkpoint["original_result"])
        self.repin()
        self.assert_gate()

    def test_stale_packet_is_not_masked_by_recovery(self):
        with self.assertRaises(self.helper.GateError) as cm:
            self.run_plan(now="2026-01-02T14:00:00+00:00")
        self.assertEqual(cm.exception.code, "PACKET_NOT_READY")

    def test_check_output_exact_actual_fenced_suffix(self):
        out = adapter.check_output(self.helper, self.response, self.packet,
                                   [self.ids[0]], self.carried, self.now)
        self.assertEqual(out["status"], "VERIFIED")
        self.assertEqual(out["event_count"], 1)
        self.assertEqual(out["semantic_sha256"], self.checkpoint["repair"]["evidence_sha256"])
        self.assertEqual(out["response_sha256"], hashlib.sha256(self.response.encode()).hexdigest())

    def test_check_output_rejects_wrong_fences_trailing_text_duplicate_or_corruption(self):
        cases = [self.response + "after suffix", self.response.replace("```text", "```json"),
                 self.response.replace("```text\nSignalEvidence", "```text\n SignalEvidence"),
                 "Receipt: duplicated\n" + self.response,
                 "AcknowledgementRecovery-v1: unrelated\n" + self.response,
                 self.original["content_text"], self.response.replace("\nReceipt: ", "\n\nReceipt: ")]
        for response in cases:
            with self.subTest(response=response[:40]), self.assertRaises(self.helper.GateError):
                adapter.check_output(self.helper, response, self.packet, [self.ids[0]], self.carried, self.now)

    def test_check_output_rejects_changed_display_ids_quarantine_or_parent(self):
        with self.assertRaises(self.helper.GateError):
            adapter.check_output(self.helper, self.response, self.packet, [self.ids[1]], self.carried, self.now)
        with self.assertRaises(self.helper.GateError):
            adapter.check_output(self.helper, self.response, self.packet, [self.ids[0]], [], self.now)
        changed = deepcopy(self.packet)
        changed["as_of"] = "2026-01-02T09:56:00+00:00"
        with self.assertRaises(self.helper.GateError):
            adapter.check_output(self.helper, self.response, changed, [self.ids[0]], self.carried, self.now)

    def test_wrong_helper_bytes_are_never_executed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "wrong_helper.py"
            path.write_text("raise RuntimeError('must not execute')\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
                adapter.load_helper(path)

    def run_cli(self, directory, command, latest=None, checkpoint_kind="missing"):
        folder = Path(directory)
        files = {"packet.json": self.packet, "latest.json": self.latest if latest is None else latest,
                 "quarantine.json": self.configured, "ids.json": [self.ids[0]],
                 "carried.json": self.carried}
        for name, value in files.items():
            (folder / name).write_text(self.helper.compact(value), encoding="utf-8")
        (folder / "delivered.txt").write_text(self.delivered, encoding="utf-8")
        (folder / "response.md").write_text(self.response, encoding="utf-8")
        checkpoint = folder / "optional-checkpoint.json"
        if checkpoint_kind == "malformed":
            checkpoint.write_text("not valid JSON", encoding="utf-8")
        argv = [sys.executable, str(Path(adapter.__file__)), command,
                "--helper", str(self.helper_path), "--packet", str(folder / "packet.json"),
                "--checkpoint", str(checkpoint), "--checkpoint-sha256", "0" * 64,
                "--now", self.now, "--current-run-id", self.current_run]
        if command == "plan":
            argv += ["--delivered", str(folder / "delivered.txt"), "--latest-result",
                     str(folder / "latest.json"), "--quarantine", str(folder / "quarantine.json")]
        else:
            argv += ["--response", str(folder / "response.md"), "--ids", str(folder / "ids.json"),
                     "--quarantine", str(folder / "carried.json")]
        return subprocess.run(argv, text=True, capture_output=True, check=False)

    def test_cli_normal_result_ignores_missing_or_bad_checkpoint(self):
        prior = deepcopy(self.original)
        prior["content_text"] = self.response
        for kind in ("missing", "malformed"):
            with tempfile.TemporaryDirectory() as directory, self.subTest(kind=kind):
                run = self.run_cli(directory, "plan", latest=prior, checkpoint_kind=kind)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertNotIn("recovery_audit", json.loads(run.stdout))

    def test_cli_failure_with_unreadable_checkpoint_stays_closed(self):
        for kind in ("missing", "malformed"):
            with tempfile.TemporaryDirectory() as directory, self.subTest(kind=kind):
                run = self.run_cli(directory, "plan", checkpoint_kind=kind)
                self.assertEqual(run.returncode, 2)
                self.assertEqual(run.stdout, "")
                self.assertIn(json.loads(run.stderr)["status"], ("READ_FAILED", "EVIDENCE_READ_FAILED"))

    def test_cli_check_output_never_reads_optional_checkpoint(self):
        for kind in ("missing", "malformed"):
            with tempfile.TemporaryDirectory() as directory, self.subTest(kind=kind):
                run = self.run_cli(directory, "check-output", checkpoint_kind=kind)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(json.loads(run.stdout)["status"], "VERIFIED")


if __name__ == "__main__":
    unittest.main()
