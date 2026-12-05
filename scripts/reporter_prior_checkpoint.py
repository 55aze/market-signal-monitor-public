#!/usr/bin/env python3
"""Pinned, offline recovery of one exact prior provider result.

No network, writes, inferred delivery, or permissive error/null fallback. The
caller supplies genuine connector reads and verifies the current receipt after
any acknowledgement. Private checkpoint bytes never belong in this source.
"""
from __future__ import annotations
import argparse
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import zlib

HELPER_SHA256 = '3bf2bfcc6f69e2f454385918d952873ed70a08f033932f6775a446d6bc66cbe3'
HELPER_BYTES = 24289
MAX_CHECKPOINT_BYTES = 2_000_000
SCHEMA = 'signal-prior-checkpoint-v1'


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def load_helper(path):
    raw = Path(path).read_bytes()
    if len(raw) != HELPER_BYTES or digest(raw) != HELPER_SHA256:
        raise ValueError('pinned helper integrity differs')
    spec = importlib.util.spec_from_file_location('checkpoint_delivery_gate', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fingerprint(result):
    return {**{key: result.get(key) for key in (
        'run_id', 'scheduled_for', 'created_at', 'chat_ref',
        'content_truncated', 'is_failure_message')},
        'content_sha256': digest(result['content_text'].encode('utf-8'))}


def checked_decompress(encoded, limit):
    compressed = base64.b64decode(encoded, validate=True)
    dec = zlib.decompressobj()
    raw = dec.decompress(compressed, limit + 1)
    if len(raw) > limit or not dec.eof or dec.unused_data or dec.unconsumed_tail:
        raise ValueError('compressed input truncated, oversized, or trailing')
    return raw


def scope(gate, result, chat_id, started_at, current_run_id=None):
    gate.require(isinstance(result, dict), 'actual provider result required', 'SOURCE_READ_FAILED')
    gate.require(result.get('chat_ref') == {'type': 'chatgpt', 'id': chat_id},
                 'prior result chat differs', 'SOURCE_READ_FAILED')
    gate.require(result.get('content_truncated') is False,
                 'prior result incomplete', 'SOURCE_READ_FAILED')
    gate.require(isinstance(result.get('run_id'), str) and bool(result['run_id']) and
                 result['run_id'] != current_run_id, 'current or missing run ID', 'SOURCE_READ_FAILED')
    gate.require(gate.instant(result.get('created_at')) < gate.instant(started_at),
                 'result does not predate this execution', 'SOURCE_READ_FAILED')
    gate.require(isinstance(result.get('content_text'), str), 'result text missing', 'SOURCE_READ_FAILED')
    # A valid recovery wrapper must retain the same chat on its original object.
    if gate.RECOVERY in result['content_text']:
        lines = [s for s in result['content_text'].splitlines() if s.startswith(gate.RECOVERY)]
        gate.require(len(lines) == 1, 'ambiguous recovery', 'SOURCE_READ_FAILED')
        sha, encoded = lines[0][len(gate.RECOVERY):].split(':', 1)
        raw = checked_decompress(encoded, gate.MAX_RESULT_BYTES)
        gate.require(digest(raw) == sha, 'recovery hash differs', 'SOURCE_READ_FAILED')
        original = gate.loads(raw.decode('utf-8'))
        gate.require(gate.RECOVERY not in original.get('content_text', ''),
                     'nested recovery', 'SOURCE_READ_FAILED')
        scope(gate, original, chat_id, started_at, current_run_id)


def select_prior(gate, actual, *, automation_id, chat_id, started_at,
                 current_run_id=None, checkpoint_loader=None, checkpoint_sha256=None):
    scope(gate, actual, chat_id, started_at, current_run_id)
    try:
        evidence = gate.read_prior_result(actual, started_at, current_run_id=current_run_id)
    except gate.GateError:
        evidence = None
    if evidence and evidence['kind'] == 'complete':
        return actual, evidence, 'actual_provider'
    gate.require(checkpoint_loader is not None and bool(checkpoint_sha256),
                 'complete prior evidence unavailable', 'EVIDENCE_READ_FAILED')
    raw = checkpoint_loader()
    gate.require(len(raw) <= MAX_CHECKPOINT_BYTES and digest(raw) == checkpoint_sha256,
                 'checkpoint bytes/hash differ', 'EVIDENCE_READ_FAILED')
    cp = gate.loads(raw.decode('utf-8'))
    gate.require(cp.get('schema') == SCHEMA and cp.get('automation_id') == automation_id and
                 cp.get('chat_id') == chat_id, 'checkpoint scope differs', 'EVIDENCE_READ_FAILED')
    gate.require(fingerprint(actual) in cp.get('allowed_stale_results', []),
                 'observed result is not the exact allowed stale pointer', 'EVIDENCE_READ_FAILED')
    source = cp['original_result']
    gate.require(source.get('encoding') == 'base64', 'unsupported original encoding', 'EVIDENCE_READ_FAILED')
    original_raw = base64.b64decode(source['content'], validate=True)
    gate.require(len(original_raw) == source['size_bytes'] <= gate.MAX_RESULT_BYTES and
                 digest(original_raw) == source['sha256'],
                 'original bytes/hash differ', 'EVIDENCE_READ_FAILED')
    original = gate.loads(original_raw.decode('utf-8'))
    scope(gate, original, chat_id, started_at, current_run_id)
    evidence = gate.read_prior_result(original, started_at, current_run_id=current_run_id)
    gate.require(evidence['kind'] == 'complete' and
                 evidence['ids'] == cp.get('required_prior_ids'),
                 'checkpoint does not prove its exact prior IDs', 'EVIDENCE_READ_FAILED')
    return original, evidence, 'pinned_checkpoint'


def run(gate, actual, *, packet_loader, delivered_loader, quarantine_loader,
        automation_id, chat_id, started_at, now, current_run_id=None,
        checkpoint_loader=None, checkpoint_sha256=None):
    prior = None
    recovery = None
    try:
        gate.require(gate.instant(started_at) <= gate.instant(now), 'execution start is in future')
        prior, evidence, source = select_prior(gate, actual, automation_id=automation_id,
            chat_id=chat_id, started_at=started_at, current_run_id=current_run_id,
            checkpoint_loader=checkpoint_loader, checkpoint_sha256=checkpoint_sha256)
        recovery = gate.recovery_suffix(prior, started_at, current_run_id=current_run_id)
        delivered = delivered_loader()
        persisted = gate.persisted_receipt(delivered, now)
        persisted_ids = set((persisted or {}).get('item_ids', []))
        proven_ids = set(evidence['ids'])
        # The incident fallback only resumes after a fresh independent readback.
        if source == 'pinned_checkpoint':
            gate.require(isinstance(gate.loads(delivered), dict) and proven_ids <= persisted_ids,
                         'recovered prior IDs not all in persisted readback', 'WRITE_FAILED')
        packet = packet_loader()
        plan = gate.plan(packet, delivered, now, latest_result=prior,
                         current_run_id=current_run_id, quarantine=quarantine_loader())
        gate.require(not proven_ids.intersection(i['id'] for i in plan['report_items']),
                     'prior IDs selected for repeat', 'EVIDENCE_READ_FAILED')
        ready = plan['ack_receipt'] is None and proven_ids <= persisted_ids
        return {'schema': 'signal-prior-plan-v1', 'status': plan['status'],
                'prior_source': source, 'prior_ids': evidence['ids'],
                'prior_result': prior, 'recovery_suffix': recovery,
                'ready_to_render': ready, 'plan': plan}
    except (gate.GateError, OSError, ValueError, KeyError, TypeError) as exc:
        result = {'schema': 'signal-prior-plan-v1', 'status': getattr(exc, 'code', 'READ_FAILED'),
                  'detail': str(exc), 'ready_to_render': False}
        if recovery is not None:
            result.update(prior_result=prior, recovery_suffix=recovery)
        return result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('helper', 'expected-script-sha256', 'latest-result', 'packet', 'delivered',
                 'quarantine', 'automation-id', 'chat-id', 'started-at', 'now', 'out'):
        p.add_argument('--' + name, required=True)
    p.add_argument('--current-run-id')
    group = p.add_mutually_exclusive_group()
    group.add_argument('--checkpoint')
    group.add_argument('--checkpoint-zlib-base64')
    p.add_argument('--checkpoint-sha256')
    a = p.parse_args(argv)
    if digest(Path(__file__).read_bytes()) != a.expected_script_sha256:
        p.error('wrapper code integrity differs')
    gate = load_helper(a.helper)
    cp_loader = None
    if a.checkpoint:
        cp_loader = lambda: Path(a.checkpoint).read_bytes()
    elif a.checkpoint_zlib_base64:
        cp_loader = lambda: checked_decompress(a.checkpoint_zlib_base64, MAX_CHECKPOINT_BYTES)
    result = run(gate, gate.loads(Path(a.latest_result).read_text(encoding='utf-8')),
        packet_loader=lambda: gate.loads(Path(a.packet).read_text(encoding='utf-8')),
        delivered_loader=lambda: Path(a.delivered).read_text(encoding='utf-8'),
        quarantine_loader=lambda: gate.loads(Path(a.quarantine).read_text(encoding='utf-8')),
        automation_id=a.automation_id, chat_id=a.chat_id, started_at=a.started_at, now=a.now,
        current_run_id=a.current_run_id, checkpoint_loader=cp_loader,
        checkpoint_sha256=a.checkpoint_sha256)
    raw = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    Path(a.out).write_bytes(raw)
    print(json.dumps({'status': result['status'], 'ready_to_render': result['ready_to_render'],
                      'out': a.out, 'size_bytes': len(raw), 'sha256': digest(raw)}))
    return 0 if 'plan' in result else 2


if __name__ == '__main__':
    raise SystemExit(main())
