"""Regression tests for processed/continuous checkpoint readback."""
import copy
import json
import unittest

from market_signal_monitor.recovery_revisions import encode_recovery
from scripts.verify_live_run import VerificationError, verify_checkpoint

OLD = '2026-01-01T00:00:00Z'
NEW = '2026-01-02T00:00:00Z'


def make_case(continuous=OLD, compressed=False):
    freshness = {'processed_through': NEW, 'continuous_through': continuous}
    recovery = dict(freshness)
    if compressed:
        recovery['fixture_padding'] = 'x' * 140000
    structure = {'freshness': dict(freshness), 'recovery': encode_recovery(recovery)}
    stream = {'status': 'fetched_and_computed', 'latest_processed_bar': NEW,
              'freshness': dict(freshness)}
    return stream, structure


def props(structure, continuous=OLD):
    raw = json.dumps(structure)
    return {'Continuous Through': {'date': {'start': continuous} if continuous else None},
            'Current Structure': {'rich_text': [{'plain_text': raw[:100]},
                                                {'text': {'content': raw[100:]}}]}}


class CheckpointTests(unittest.TestCase):
    def test_gap_does_not_fail_valid_readback(self):
        stream, structure = make_case()
        verify_checkpoint(stream, props(structure))

    def test_compressed_readback(self):
        stream, structure = make_case(compressed=True)
        self.assertEqual(structure['recovery']['encoding'], 'json+zlib+base64-v1')
        verify_checkpoint(stream, props(structure))

    def test_tampered_envelope(self):
        stream, structure = make_case(compressed=True)
        structure['recovery']['continuous_through'] = NEW
        with self.assertRaises(VerificationError):
            verify_checkpoint(stream, props(structure))

    def test_wrong_processed_is_rejected(self):
        stream, structure = make_case()
        structure['recovery']['processed_through'] = OLD
        with self.assertRaises(VerificationError):
            verify_checkpoint(stream, props(structure))

    def test_wrong_continuous_is_rejected(self):
        stream, structure = make_case()
        with self.assertRaises(VerificationError):
            verify_checkpoint(stream, props(structure, NEW))

    def test_wrong_freshness_is_rejected(self):
        stream, structure = make_case()
        structure['freshness']['continuous_through'] = NEW
        with self.assertRaises(VerificationError):
            verify_checkpoint(stream, props(structure))

    def test_legacy_check_not_relaxed(self):
        stream = {'status': 'fetched_and_computed', 'latest_processed_bar': NEW}
        with self.assertRaises(VerificationError):
            verify_checkpoint(stream, props({}))
        verify_checkpoint(stream, props({}, NEW))

    def test_skip_not_due_uses_continuous(self):
        stream, structure = make_case()
        stream.update(status='skipped_not_due', latest_processed_bar=OLD)
        verify_checkpoint(stream, props(structure))

    def test_null_continuous(self):
        stream, structure = make_case(continuous=None)
        verify_checkpoint(stream, props(structure, None))

    def test_recovered_continuity(self):
        stream, structure = make_case(continuous=NEW)
        verify_checkpoint(stream, props(structure, NEW))

    def test_corrupt_payload_rejected(self):
        stream, structure = make_case(compressed=True)
        structure['recovery']['payload'] = 'invalid!'
        with self.assertRaises(Exception):
            verify_checkpoint(stream, props(structure))


if __name__ == '__main__':
    unittest.main()
