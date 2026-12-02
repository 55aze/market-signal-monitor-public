#!/usr/bin/env python3
"""Compatibility bridge: actual provider results + private immutable evidence.

All connector inputs are original tool results, never reconstructed reports.
This offline runner proposes files; only a successful version-guarded Library
replace and exact readback authorize releasing a newly reserved response.
"""
from __future__ import annotations
import argparse
from copy import deepcopy
import hashlib
from pathlib import Path
import re
import sys

import reporter_delivery as gate
from reporter_dispatch import canonical, dispatch_id

SCHEMA = 'signal-provider-bridge-v1'
PREFIX = 'SignalDispatch-v1: '
MARKER = re.compile(r'SignalDispatch-v1: ([0-9a-f]{24}):([0-9a-f]{64}):([0-9a-f]{64})\Z')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(value):
    return canonical(value).encode('utf-8')


def check(ok, detail, code='BRIDGE_INVALID'):
    gate.require(ok, detail, code)


def source(result, now, current_run_id):
    """Validate the original provider envelope without manufacturing another one."""
    check(isinstance(result, dict), 'actual provider result required', 'SOURCE_READ_FAILED')
    check(result.get('content_truncated') is False, 'provider result incomplete', 'SOURCE_READ_FAILED')
    run = result.get('run_id')
    check(isinstance(run, str) and bool(run), 'provider run ID missing', 'SOURCE_READ_FAILED')
    check(run != current_run_id, 'current run/retry is not prior evidence', 'SOURCE_READ_FAILED')
    check(gate.instant(result.get('created_at')) < gate.instant(now), 'result not prior', 'SOURCE_READ_FAILED')
    body = result.get('content_text')
    check(isinstance(body, str) and len(body.encode()) <= gate.MAX_RESULT_BYTES,
          'provider body unavailable', 'SOURCE_READ_FAILED')
    return result


def initialize(automation_id, destination, delivered, quarantine, baseline_result, now, current_run_id):
    """Only at a scheduler-verified cutover with no old-format run still active."""
    source(baseline_result, now, current_run_id)
    prior = gate.read_prior_result(baseline_result, now, current_run_id=current_run_id)
    receipt = gate.persisted_receipt(delivered, now)
    known = set((receipt or {}).get('item_ids', []))
    q = [gate.visible_receipt(x) for x in quarantine]
    if prior['kind'] == 'complete':
        check(set(prior['ids']) <= known, 'finish legacy acknowledgement before cutover')
    elif prior['kind'] == 'unconfirmed':
        check(set(prior['ids']) <= known | {i for x in q for i in x['item_ids']}, 'legacy claim unaccounted for')
    else:
        check(prior['kind'] == 'no_claim', 'cutover needs a readable actual baseline')
    check(bool(automation_id and destination and receipt), 'configured scope and established receipt required')
    return dict(schema=SCHEMA, automation_id=automation_id, destination=destination,
                cutover_at=now, baseline_result=deepcopy(baseline_result),
                baseline_delivered_ids=receipt['item_ids'][:], baseline_receipt=deepcopy(receipt),
                quarantine=q, claims={}, captures=[])


def validate_registry(registry):
    check(isinstance(registry, dict) and registry.get('schema') == SCHEMA, 'registry unavailable or wrong schema')
    check(bool(registry.get('automation_id')) and bool(registry.get('destination')), 'registry scope missing')
    gate.instant(registry['cutover_at'])
    check(isinstance(registry.get('claims'), dict) and isinstance(registry.get('captures'), list), 'registry incomplete')
    for q in registry['quarantine']:
        gate.visible_receipt(q)
    gate.item_ids(registry['baseline_delivered_ids'])
    baseline = gate.persisted_receipt(gate.compact(registry['baseline_receipt']), registry['cutover_at'])
    check(baseline['item_ids'] == registry['baseline_delivered_ids'], 'baseline receipt differs')
    if registry['baseline_result'] is None:
        snapshot = registry.get('accounted_baseline')
        check(isinstance(snapshot, dict) and snapshot.get('sha256') == sha(encoded(snapshot.get('value'))),
              'accounted bootstrap snapshot missing/changed')
        value = snapshot['value']
        validate_accounted_baseline(registry['automation_id'], registry['destination'],
            value['packet'], gate.compact(registry['baseline_receipt']), value['quarantine'],
            value['provider_read'], registry['cutover_at'])
        check(all(q in registry['quarantine'] for q in value['quarantine']),
              'bootstrap quarantine cannot be removed')
    else:
        source(registry['baseline_result'], registry['cutover_at'], None)
    owner = set()
    for did, claim in registry['claims'].items():
        ids = gate.item_ids(claim['item_ids'], nonempty=True)
        check(did == dispatch_id(registry['destination'], ids), 'claim identity differs')
        check(not owner.intersection(ids), 'overlapping dispatch reservation')
        owner.update(ids)
        check(claim['run_id'] and claim['manifest_ref']['sha256'] == claim['manifest_sha256'], 'claim provenance missing')
        validate_ref(claim['manifest_ref'])
        gate.instant(claim['at'])
    for capture in registry['captures']:
        check(capture['sha256'] == sha(encoded(capture['result'])), 'stored provider result changed')
    return registry


def validate_ref(ref):
    check(isinstance(ref, dict) and all(isinstance(ref.get(k), str) and bool(ref[k])
          for k in ('library_file_id', 'file_id', 'file_name', 'sha256')), 'immutable Library reference required')
    check(re.fullmatch('[0-9a-f]{64}', ref['sha256']) is not None and
          type(ref.get('size_bytes')) is int and ref['size_bytes'] > 0, 'invalid evidence digest/size')


def validate_manifest(raw, ref, registry, claim):
    validate_ref(ref)
    check(len(raw) == ref['size_bytes'] and sha(raw) == ref['sha256'], 'evidence bytes/hash differ', 'EVIDENCE_READ_FAILED')
    value = gate.loads(raw.decode('utf-8'))
    check(value['schema'] == SCHEMA, 'manifest schema differs')
    check(value['automation_id'] == registry['automation_id'] and value['destination'] == registry['destination'], 'manifest scope differs')
    gate.validate_packet(value['source_packet'], value['prepared_at'])
    ids = gate.item_ids(value['item_ids'], nonempty=True)
    check(value['dispatch_id'] == dispatch_id(value['destination'], ids), 'manifest dispatch differs')
    check([i for i in value['source_packet']['acknowledgement_ids'] if i in set(ids)] == ids,
          'manifest subset differs')
    check(value['rendered_ids'] == ids and sha(value['body'].encode()) == value['body_sha256'], 'rendered body differs')
    check(value['run_id'] == claim['run_id'] and ids == claim['item_ids'], 'claim/manifest differs')
    for asset in value.get('assets', []):
        check(sha(asset['content'].encode()) == asset['sha256'], 'frozen render asset differs')
    return value


def read_prior(result, registry, load_manifest, now, current_run_id, covered_ids=()):
    """Use healthy legacy v3 unchanged; new proof is exact actual body + short marker."""
    source(result, now, current_run_id)
    content = result['content_text']
    claims = registry['claims']
    owned = {did: c for did, c in claims.items() if c['run_id'] == result['run_id']}
    # The validated persisted receipt is already authoritative for these IDs.
    # Do not reopen full historical assets, and do not derive a new ack here.
    covered = set(covered_ids)
    if owned and all(set(c['item_ids']) <= covered for c in owned.values()):
        return {'kind': 'already_recorded', 'ids': []}
    if PREFIX not in content:
        # A registered run whose marker vanished stays unknown. Never reinterpret
        # its error as non-delivery or manufacture a legacy result for it.
        if owned:
            return {'kind': 'unknown', 'ids': [], 'detail': 'registered result lost marker'}
        try:
            return gate.read_prior_result(result, now, current_run_id=current_run_id)
        except gate.GateError as exc:
            if exc.code != 'EVIDENCE_READ_FAILED':
                raise
            # After a verified cutover every NEW send must be reserved. A genuine
            # error-only result is not a new claim and cannot block unrelated IDs.
            # Unknown legacy manifests/receipts remain fail-closed, not ignored.
            if (gate.instant(result['created_at']) >= gate.instant(registry['cutover_at']) and
                    gate.MARKER not in content and gate.RECOVERY not in content and
                    gate.extract_legacy_receipt(content) is None and
                    any(c in content for c in ('EVIDENCE_READ_FAILED', 'WRITE_FAILED', 'RECEIPT_READ_FAILED'))):
                return {'kind': 'no_claim', 'ids': [], 'detail': 'post-cutover error only'}
            raise
    try:
        check(content.count(PREFIX) == 1 and '\n\n' in content, 'one final short marker required', 'EVIDENCE_READ_FAILED')
        body, marker = content.rsplit('\n\n', 1)
        matched = MARKER.fullmatch(marker)
        check(matched is not None, 'marker corrupted', 'EVIDENCE_READ_FAILED')
        did, evidence_sha, body_sha = matched.groups()
        check(did in owned, 'marker is not bound to this actual run', 'SOURCE_READ_FAILED')
        claim = owned[did]
        check(claim['manifest_sha256'] == evidence_sha, 'manifest marker differs', 'EVIDENCE_READ_FAILED')
        raw = load_manifest(did, claim['manifest_ref'])
        manifest = validate_manifest(raw, claim['manifest_ref'], registry, claim)
        check(not result.get('is_failure_message'), 'provider reports failure', 'EVIDENCE_READ_FAILED')
        check(body == manifest['body'] and sha(body.encode()) == body_sha == manifest['body_sha256'],
              'actual prior body differs', 'EVIDENCE_READ_FAILED')
        check(gate.instant(manifest['prepared_at']) <= gate.instant(result['created_at']), 'result predates preparation')
        return {'kind': 'complete', 'ids': manifest['item_ids'], 'source_run_id': result['run_id'],
                'dispatch_id': did, 'manifest_sha256': evidence_sha}
    except (OSError, gate.GateError, UnicodeError) as exc:
        if owned and getattr(exc, 'code', '') != 'SOURCE_READ_FAILED':
            return {'kind': 'unknown', 'ids': [], 'detail': str(exc)}
        raise


def plan(packet, delivered, registry, result, load_manifest, now, current_run_id):
    gate.validate_packet(packet, now)  # always validate every parent line first
    validate_registry(registry)
    check(gate.instant(now) >= gate.instant(registry['cutover_at']), 'before cutover')
    persisted = gate.persisted_receipt(delivered, now)
    check(persisted is not None, 'established receipt missing', 'RECEIPT_READ_FAILED')
    candidate = deepcopy(registry)
    originals = [c['result'] for c in registry['captures']]
    if result is not None:
        source(result, now, current_run_id)
        h = sha(encoded(result))
        if h not in {c['sha256'] for c in candidate['captures']}:
            candidate['captures'].append({'sha256': h, 'result': deepcopy(result)})
            originals.append(result)
    proven, uncertainty = registry['baseline_delivered_ids'][:], []
    covered = set(persisted['item_ids']) | set(proven)
    evidence_cache = {}
    def load_once(did, ref):
        key = (did, ref['sha256'])
        if key not in evidence_cache:
            try:
                evidence_cache[key] = load_manifest(did, ref)
            except OSError as exc:
                evidence_cache[key] = exc
        value = evidence_cache[key]
        if isinstance(value, OSError):
            raise value
        return value
    for actual in originals:
        prior = read_prior(actual, registry, load_once, now, current_run_id, covered)
        if prior['kind'] == 'complete':
            proven.extend(prior['ids'])
        elif prior['kind'] == 'unconfirmed':
            claim = prior['receipt']
            if claim not in candidate['quarantine']:
                candidate['quarantine'].append(claim)
        elif prior['kind'] == 'unknown':
            uncertainty.append(actual['run_id'])
    old = persisted['item_ids']
    union = list(dict.fromkeys(old + proven))
    reserved = {i for c in registry['claims'].values() for i in c['item_ids']}
    qids = {i for q in candidate['quarantine'] for i in q['item_ids']}
    selected = [i for i in packet['acknowledgement_ids'] if i not in set(union) | reserved | qids]
    ack = None
    if set(proven) - set(old):
        ack = {**gate.make_receipt(union), 'delivered_at': None, 'delivery_evidence': 'prior_complete_report'}
    return {'status': 'READY' if selected else 'SILENT', 'item_ids': selected,
            'report_items': [i for i in packet['report_items'] if i['id'] in set(selected)],
            'ack_receipt': ack, 'registry_candidate': candidate,
            'registry_changed': candidate != registry,
            'unknown_ids': sorted(reserved - set(union)), 'quarantine_ids': sorted(qids - set(union)),
            'unverified_result_runs': uncertainty, 'notify': bool(selected),
            'evidence_read_count': len(evidence_cache)}


def required_evidence(packet, delivered, registry, result, now, current_run_id):
    """Discover only exact unacknowledged evidence needed, without fetching bytes.

    Uses the same validation/parser as plan. A known unavailable manifest is
    unknown, never an ack. This output is only a download list, not a decision.
    """
    needed = {}
    def collect(did, ref):
        needed[did] = {'dispatch_id': did, **deepcopy(ref)}
        raise FileNotFoundError('evidence discovery only')
    plan(packet, delivered, registry, result, collect, now, current_run_id)
    return {'manifests': list(needed.values()), 'max_full_downloads': len(needed),
            'max_full_download_bytes': sum(r['size_bytes'] for r in needed.values())}



def automation_read(provider_read, automation_id):
    check(isinstance(provider_read, dict) and not provider_read.get('isError') and
          provider_read.get('status') != 'ERROR', 'automation read failed', 'SOURCE_READ_FAILED')
    entries = provider_read.get('automations')
    check(isinstance(entries, list) and len(entries) == 1, 'one exact automation read required', 'SOURCE_READ_FAILED')
    task = entries[0]
    check(isinstance(task, dict) and task.get('id') == automation_id,
          'automation scope differs', 'SOURCE_READ_FAILED')
    details = task.get('run_details')
    check(isinstance(details, dict) and 'latest_result' in details,
          'provider result field unavailable', 'SOURCE_READ_FAILED')
    return task, details


def validate_accounted_baseline(automation_id, destination, packet, delivered, quarantine, provider_read, now):
    """Explicit null is bootstrap-safe only when the FULL outbox is accounted for."""
    task, details = automation_read(provider_read, automation_id)
    check(task.get('conversation_id') == destination and bool(destination),
          'bootstrap destination differs', 'SOURCE_READ_FAILED')
    check(details['latest_result'] is None, 'use normal init for an available prior result')
    last = details.get('last_run')
    check(isinstance(last, dict) and isinstance(last.get('id'), str) and bool(last['id']) and
          last.get('recorded_status') in {'completed', 'no_update'},
          'bootstrap requires a recorded closed legacy run', 'SOURCE_READ_FAILED')
    check(gate.instant(last.get('started_at')) < gate.instant(now), 'bootstrap run is not prior', 'SOURCE_READ_FAILED')
    gate.validate_packet(packet, now)
    check(packet['batch']['remaining'] == 0, 'bounded outbox cannot establish cutover coverage')
    receipt = gate.persisted_receipt(delivered, now)
    check(receipt is not None and bool(receipt['item_ids']), 'established receipt required', 'RECEIPT_READ_FAILED')
    q = [gate.visible_receipt(x) for x in quarantine]
    known = set(receipt['item_ids']) | {i for claim in q for i in claim['item_ids']}
    check(set(packet['acknowledgement_ids']) <= known, 'unaccounted pending IDs prevent cutover')
    return receipt, q


def initialize_accounted(automation_id, destination, packet, delivered, quarantine, provider_read, now):
    receipt, q = validate_accounted_baseline(automation_id, destination, packet, delivered,
                                           quarantine, provider_read, now)
    value = {'packet': {k:deepcopy(packet[k]) for k in gate.DELIVERY_KEYS},
             'quarantine': deepcopy(q), 'provider_read': deepcopy(provider_read)}
    return dict(schema=SCHEMA, automation_id=automation_id, destination=destination,
                cutover_at=now, baseline_result=None, accounted_baseline={'value':value,'sha256':sha(encoded(value))},
                baseline_delivered_ids=receipt['item_ids'][:], baseline_receipt=deepcopy(receipt),
                quarantine=q, claims={}, captures=[])


def live_inputs(provider_read, registry_raw, registry_ref, automation_id, destination,
                registry_library_id, now, current_run_id):
    """Production read boundary; pass original tool payloads, never a success stub.

    A successful native read may explicitly have latest_result=null. A failed,
    absent, wrong-scope or truncated read is not that state. Durable reservations
    make an explicit null safe after verified cutover; no legacy fallback exists.
    """
    task, details = automation_read(provider_read, automation_id)
    check(isinstance(current_run_id, str) and bool(current_run_id),
          'actual current run ID required', 'SOURCE_READ_FAILED')
    running = details.get('last_run')
    check(isinstance(running, dict) and running.get('id') == current_run_id,
          'current execution is not the recorded run', 'SOURCE_READ_FAILED')
    check(gate.instant(running.get('started_at')) <= gate.instant(now),
          'current run has not started', 'SOURCE_READ_FAILED')
    result = details['latest_result']
    task_destination = task.get('conversation_id')
    if task_destination is not None:
        check(task_destination == destination, 'task destination differs', 'SOURCE_READ_FAILED')
    if result is not None:
        source(result, now, current_run_id)
        chat = result.get('chat_ref')
        check(isinstance(chat, dict) and chat.get('id') == destination and chat.get('type') == 'chatgpt',
              'actual result destination binding missing/different', 'SOURCE_READ_FAILED')
    else:
        check(task_destination == destination,
              'null result needs configured destination binding', 'SOURCE_READ_FAILED')
    check(isinstance(registry_library_id, str) and bool(registry_library_id), 'pinned registry Library ID required')
    validate_ref(registry_ref)
    check(registry_ref['library_file_id'] == registry_library_id,
          'wrong persistent registry', 'REGISTRY_READ_FAILED')
    version = registry_ref.get('current_version_number')
    check(type(version) is int and version >= 0, 'registry version unavailable', 'REGISTRY_READ_FAILED')
    check(len(registry_raw) == registry_ref['size_bytes'] and sha(registry_raw) == registry_ref['sha256'],
          'registry readback bytes differ', 'REGISTRY_READ_FAILED')
    registry = validate_registry(gate.loads(registry_raw.decode('utf-8')))
    check(registry['automation_id'] == automation_id and registry['destination'] == destination,
          'registry scope differs', 'REGISTRY_READ_FAILED')
    return registry, result, version


def prepare(packet, decision, registry, body, rendered_ids, now, run_id, assets=None):
    gate.validate_packet(packet, now)
    validate_registry(registry)
    check(decision.get('ack_receipt') is None, 'persist prior acknowledgement before new report', 'WRITE_FAILED')
    ids = gate.item_ids(decision['item_ids'], nonempty=True)
    check(ids == rendered_ids and isinstance(body, str) and bool(body), 'render coverage incomplete')
    check(PREFIX not in body and gate.MARKER not in body and gate.RECOVERY not in body, 'body contains machine ledger')
    check([i for i in packet['acknowledgement_ids'] if i in set(ids)] == ids, 'render subset differs')
    check(isinstance(run_id, str) and bool(run_id), 'actual current run ID required')
    value = dict(schema=SCHEMA, dispatch_id=dispatch_id(registry['destination'], ids),
                 automation_id=registry['automation_id'], destination=registry['destination'], run_id=run_id,
                 prepared_at=now, source_packet={k: deepcopy(packet[k]) for k in gate.DELIVERY_KEYS},
                 item_ids=ids, rendered_ids=rendered_ids, body=body, body_sha256=sha(body.encode()), assets=assets or [])
    for asset in value['assets']:
        check(sha(asset['content'].encode()) == asset['sha256'], 'render asset hash differs')
    return encoded(value)


def reserve(registry, packet, delivered, manifest_raw, ref, now):
    """Candidate only. Must CAS-replace the registry at its observed version."""
    validate_registry(registry)
    gate.validate_packet(packet, now)
    receipt = gate.persisted_receipt(delivered, now)
    check(receipt is not None, 'receipt unavailable')
    m = gate.loads(manifest_raw.decode())
    claim = dict(run_id=m['run_id'], item_ids=m['item_ids'], at=now,
                 manifest_sha256=sha(manifest_raw), manifest_ref=deepcopy(ref))
    validate_manifest(manifest_raw, ref, registry, claim)
    blocked = set(receipt['item_ids']) | {i for c in registry['claims'].values() for i in c['item_ids']}
    blocked |= {i for q in registry['quarantine'] for i in q['item_ids']}
    check(not blocked.intersection(m['item_ids']), 'already covered/reserved/quarantined; no release', 'RESERVATION_CONFLICT')
    source_items = {i['id']: i for i in m['source_packet']['report_items']}
    current = {i['id']: i for i in packet['report_items']}
    check(all(current.get(i) == source_items[i] for i in m['item_ids']), 'prepared items no longer in current outbox')
    result = deepcopy(registry)
    result['claims'][m['dispatch_id']] = claim
    return result


def release(before, candidate, actual, write_result, expected_version, library_file_id, manifest_raw):
    """Only direct successful CAS result + exact persisted candidate permit output.

    A lost/ambiguous CAS response does not permit release, even if a later read
    finds this reservation. On any new invocation, reserve will reject it.
    """
    validate_registry(before)
    validate_registry(candidate)
    check(write_result.get('status') == 'succeeded' and write_result.get('operation') == 'replace_library_file',
          'CAS did not succeed', 'WRITE_FAILED')
    check(write_result.get('library_file_id') == library_file_id and
          write_result.get('current_version_number') == expected_version + 1,
          'CAS target/version differs', 'WRITE_FAILED')
    check(encoded(actual) == encoded(candidate), 'exact CAS readback differs', 'WRITE_FAILED')
    added = set(candidate['claims']) - set(before['claims'])
    check(len(added) == 1 and all(candidate['claims'][k] == v for k, v in before['claims'].items()),
          'release requires exactly one new reservation')
    did = added.pop()
    expected = deepcopy(before)
    expected['claims'][did] = candidate['claims'][did]
    check(candidate == expected, 'release candidate changed unrelated registry state')
    check(sha(manifest_raw) == candidate['claims'][did]['manifest_sha256'], 'release manifest differs')
    m = validate_manifest(manifest_raw, candidate['claims'][did]['manifest_ref'], candidate, candidate['claims'][did])
    return m['body'] + '\n\n' + PREFIX + did + ':' + sha(manifest_raw) + ':' + m['body_sha256']


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command', choices=['init', 'init-accounted', 'requirements', 'plan', 'live-requirements', 'live-plan', 'prepare', 'reserve', 'release'])
    for key in ['registry', 'packet', 'delivered', 'quarantine', 'provider-result', 'decision', 'body',
                'rendered-ids', 'assets', 'manifest', 'manifest-ref', 'candidate', 'actual', 'write-result',
                'provider-read', 'registry-ref', 'out']:
        p.add_argument('--'+key, type=Path)
    p.add_argument('--manifest-dir', type=Path)
    for key in ['now', 'run-id', 'automation-id', 'destination', 'library-file-id']:
        p.add_argument('--'+key, required=key in {'automation-id','destination'})
    p.add_argument('--expected-version', type=int)
    a = p.parse_args(argv)
    def read(path):
        check(path is not None, 'CLI input missing')
        value = gate.loads(path.read_text())
        if isinstance(value, dict) and value.get('schema') == SCHEMA:
            check(value['automation_id'] == a.automation_id and value['destination'] == a.destination,
                  'configured automation/destination differs')
        return value
    def raw(path):
        check(path is not None, 'CLI input missing')
        return path.read_bytes()
    def manifests(did, ref):
        check(a.manifest_dir is not None, 'manifest directory missing')
        return (a.manifest_dir / (did+'.json')).read_bytes()
    try:
        if a.command == 'init':
            out = initialize(a.automation_id, a.destination, raw(a.delivered).decode(), read(a.quarantine),
                             read(a.provider_result), a.now, a.run_id)
        elif a.command == 'init-accounted':
            out = initialize_accounted(a.automation_id, a.destination, read(a.packet),
                raw(a.delivered).decode(), read(a.quarantine), read(a.provider_read), a.now)
        elif a.command in {'live-requirements', 'live-plan'}:
            registry, result, version = live_inputs(read(a.provider_read), raw(a.registry),
                read(a.registry_ref), a.automation_id, a.destination, a.library_file_id, a.now, a.run_id)
            if a.command == 'live-requirements':
                out = required_evidence(read(a.packet), raw(a.delivered).decode(), registry, result, a.now, a.run_id)
            else:
                out = plan(read(a.packet), raw(a.delivered).decode(), registry, result, manifests, a.now, a.run_id)
            out['registry_expected_version'] = version
            out['registry_library_file_id'] = a.library_file_id
        elif a.command == 'requirements':
            out = required_evidence(read(a.packet), raw(a.delivered).decode(), read(a.registry),
                                    read(a.provider_result) if a.provider_result else None, a.now, a.run_id)
        elif a.command == 'plan':
            out = plan(read(a.packet), raw(a.delivered).decode(), read(a.registry),
                       read(a.provider_result) if a.provider_result else None, manifests, a.now, a.run_id)
        elif a.command == 'prepare':
            out = prepare(read(a.packet), read(a.decision), read(a.registry), raw(a.body).decode(),
                          read(a.rendered_ids), a.now, a.run_id, read(a.assets) if a.assets else [])
        elif a.command == 'reserve':
            out = reserve(read(a.registry), read(a.packet), raw(a.delivered).decode(), raw(a.manifest),
                          read(a.manifest_ref), a.now)
        else:
            out = release(read(a.registry), read(a.candidate), read(a.actual), read(a.write_result),
                          a.expected_version, a.library_file_id, raw(a.manifest))
        data = out if isinstance(out, bytes) else (out.encode() if isinstance(out, str) else encoded(out))
        check(a.out is not None, 'output file required; do not print private evidence')
        a.out.write_bytes(data)
        print(canonical({'status':'OK', 'output':str(a.out), 'bytes':len(data), 'sha256':sha(data)}))
        return 0
    except (OSError, ValueError, KeyError, TypeError, UnicodeError) as exc:
        print(canonical({'status':getattr(exc,'code','READ_FAILED'), 'detail':str(exc)}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
