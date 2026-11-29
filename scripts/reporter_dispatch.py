#!/usr/bin/env python3
"""Durable dispatch journal. No production sender is installed by this module.

The existing pending outbox remains authoritative. This journal is delivery
metadata, never a source of new signals. A transport adapter must obtain its own
provider observations; caller-supplied JSON is not a trusted delivery receipt.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
import sys

import reporter_delivery as gate

VERSION = 'signal-dispatch-v1'
MAX_RECORD_BYTES = 170_000


def canonical(value):
    import json
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(',', ':'))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def body_hash(body):
    gate.require(isinstance(body, str) and bool(body.strip()), 'empty report body')
    return hashlib.sha256(body.encode()).hexdigest()


def require(ok, detail):
    gate.require(ok, detail, 'JOURNAL_INVALID')


def dispatch_id(destination, ids):
    require(isinstance(destination, str) and bool(destination.strip()), 'missing destination')
    gate.item_ids(ids, nonempty=True)
    return gate.identity(VERSION, destination, sorted(ids))


def record_key(value):
    return f"{value['dispatch_id']}:{value['sequence']:06d}"


def validate_record(record):
    require(isinstance(record, dict), 'record must be an object')
    require(set(record) == {'value', 'sha256'}, 'record envelope fields differ')
    value = record['value']
    require(digest(value) == record['sha256'], 'record checksum mismatch')
    require(value.get('version') == VERSION, 'record version differs')
    require(type(value.get('sequence')) is int and value['sequence'] >= 0, 'bad sequence')
    require(isinstance(value.get('dispatch_id'), str) and gate.ID.fullmatch(value['dispatch_id']),
            'bad dispatch ID')
    require(len(canonical(record).encode()) <= MAX_RECORD_BYTES, 'record exceeds storage budget')
    gate.instant(value.get('at'))
    return value


def validate_observation(observation, manifest, attempt, now, *, provider):
    """Structural binding only; provider authenticity comes from the adapter boundary."""
    require(isinstance(observation, dict), 'missing provider observation')
    require(observation.get('provider') == provider and bool(provider), 'provider differs')
    for field, expected in (
        ('destination', manifest['destination']), ('dispatch_id', manifest['dispatch_id']),
        ('attempt_id', attempt['attempt_id']), ('run_id', attempt['run_id']),
        ('payload_sha256', manifest['payload_sha256']),
    ):
        require(observation.get(field) == expected, f'observation {field} differs')
    require(observation.get('source') in {'send_response', 'provider_query'}, 'untrusted source')
    observed_at = gate.instant(observation.get('observed_at'))
    require(gate.instant(attempt['at']) <= observed_at <= gate.instant(now), 'observation time differs')
    require(isinstance(observation.get('source_ref'), str) and bool(observation['source_ref']),
            'missing immutable provider reference')
    outcome = observation.get('outcome')
    require(outcome in {'delivered', 'not_sent', 'unknown'}, 'invalid outcome')
    ids = gate.item_ids(observation.get('item_ids'))
    require([i for i in manifest['item_ids'] if i in set(ids)] == ids, 'receipt subset/order differs')
    if outcome == 'delivered':
        require(bool(ids) and isinstance(observation.get('message_id'), str) and
                bool(observation['message_id']), 'delivery requires message and exact items')
        require(isinstance(observation.get('content_text'), str) and
                body_hash(observation['content_text']) == manifest['payload_sha256'],
                'readback content differs; metadata hash alone is insufficient')
        delivered_at = gate.instant(observation.get('delivered_at'))
        require(gate.instant(attempt['at']) <= delivered_at <= observed_at, 'invalid delivery time')
    else:
        require(not ids, 'non-delivery observation cannot confirm items')
    return observation


def read_journal(records, destination, now):
    """Read every immutable record; never consult a mutable latest pointer."""
    groups, keys = {}, set()
    for record in records:
        value = validate_record(record)
        require(gate.instant(value['at']) <= gate.instant(now), 'future journal record')
        key = record_key(value)
        require(key not in keys, 'duplicate journal key; writer serialization failed')
        keys.add(key)
        groups.setdefault(value['dispatch_id'], []).append(record)
    states, owner = {}, {}
    for did, chain in groups.items():
        chain.sort(key=lambda r: r['value']['sequence'])
        previous = None
        manifest = attempt = None
        confirmed = set()
        status = 'not_sent'
        for seq, record in enumerate(chain):
            value = record['value']
            require(value['sequence'] == seq and value.get('previous') == previous, 'broken journal chain')
            if seq:
                require(gate.instant(value['at']) >= gate.instant(chain[seq-1]['value']['at']),
                        'journal time moved backwards')
            previous = record['sha256']
            if seq == 0:
                require(value['kind'] == 'prepared', 'first record is not prepared')
                manifest = value
                gate.validate_packet(value['source_packet'], value['at'])
                ids = gate.item_ids(value['item_ids'], nonempty=True)
                require(dispatch_id(value['destination'], ids) == did, 'dispatch identity mismatch')
                require([i for i in value['source_packet']['acknowledgement_ids'] if i in set(ids)] == ids,
                        'manifest IDs not exact parent subset')
                require(body_hash(value['body']) == value['payload_sha256'], 'prepared body corrupted')
                require(value['rendered_ids'] == ids, 'renderer did not cover selected IDs')
            elif value['kind'] == 'attempt':
                require(status == 'not_sent' and not confirmed, 'attempt after unknown/delivered outcome')
                require(isinstance(value.get('run_id'), str) and bool(value['run_id']), 'missing actual run ID')
                require(value.get('attempt_id') == gate.identity('attempt', did, seq), 'attempt identity differs')
                attempt, status = value, 'unknown'
            elif value['kind'] == 'observation':
                require(attempt is not None, 'observation before attempt')
                obs = validate_observation(value['observation'], manifest, attempt, value['at'],
                                           provider=value['provider'])
                outcome = obs['outcome']
                if outcome == 'not_sent':
                    require(not confirmed and status != 'delivered', 'negative proof contradicts delivery')
                    status = 'not_sent'
                elif outcome == 'delivered':
                    require(status in {'unknown', 'partial', 'delivered'}, 'delivery contradicts not-sent proof')
                    confirmed.update(obs['item_ids'])
                    status = 'delivered' if confirmed == set(manifest['item_ids']) else 'partial'
                # unknown never downgrades a confirmed observation
            else:
                require(False, 'unsupported journal transition')
        if manifest['destination'] != destination:
            continue
        for item in manifest['item_ids']:
            require(item not in owner, 'event reserved by multiple dispatches')
            owner[item] = did
        states[did] = {'manifest': manifest, 'attempt': attempt, 'status': status,
                       'confirmed_ids': [i for i in manifest['item_ids'] if i in confirmed],
                       'chain': chain}
    return states


def plan(packet, delivered, quarantine, records, destination, now):
    # Validate all parent fields before suppressing ANY covered/quarantined ID.
    gate.validate_packet(packet, now)
    receipt = gate.persisted_receipt(delivered, now)
    states = read_journal(records, destination, now)
    covered = set((receipt or {}).get('item_ids', []))
    withheld = set()
    for claim in quarantine:
        withheld.update(gate.visible_receipt(claim)['item_ids'])
    reserved, unknown, proven = set(), set(), []
    for state in states.values():
        manifest = state['manifest']
        # A reused ID with changed signal content must not be silently suppressed.
        known_items = {i['id']: i for i in manifest['source_packet']['report_items']}
        for item in packet['report_items']:
            if item['id'] in manifest['item_ids']:
                require(item == known_items[item['id']], 'pending event changed after preparation')
        reserved.update(manifest['item_ids'])
        proven.extend(state['confirmed_ids'])
        if state['status'] in {'unknown', 'partial'}:
            unknown.update(set(manifest['item_ids']) - set(state['confirmed_ids']))
    covered.update(proven)
    blocked = (withheld | reserved) - covered
    ids = [i for i in packet['acknowledgement_ids'] if i not in covered | blocked]
    if ids:
        gate.require(bool(receipt or proven), 'no established prior delivery', 'DELIVERY_UNCONFIRMED')
    union = list(dict.fromkeys((receipt or {}).get('item_ids', []) + proven))
    ack = None
    if set(proven) - set((receipt or {}).get('item_ids', [])):
        ack = {**gate.make_receipt(union), 'delivered_at': None,
               'delivery_evidence': 'prior_complete_report'}
    return {'status': 'READY' if ids else ('DELIVERY_UNKNOWN' if unknown - covered else 'SILENT'),
            'dispatch_id': dispatch_id(destination, ids) if ids else None,
            'item_ids': ids, 'report_items': [i for i in packet['report_items'] if i['id'] in set(ids)],
            'ack_receipt': ack, 'unknown_ids': sorted(unknown - covered),
            'quarantine_ids': sorted(withheld - covered),
            'retryable_dispatch_ids': [k for k, s in states.items() if s['status'] == 'not_sent'],
            'notify': bool(ids)}


class SQLiteJournal:
    """Atomic local fixture/workspace store; not durable across hosted runner lifetimes."""
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute('CREATE TABLE IF NOT EXISTS journal (key TEXT PRIMARY KEY, record TEXT NOT NULL)')
        self.db.commit()

    def records(self):
        return [gate.loads(row[0]) for row in self.db.execute('SELECT record FROM journal ORDER BY key')]

    def append(self, value):
        record = {'value': deepcopy(value), 'sha256': digest(value)}
        validate_record(record)
        key = record_key(value)
        try:
            with self.db:
                self.db.execute('BEGIN IMMEDIATE')
                if self.db.execute('SELECT 1 FROM journal WHERE key=?', (key,)).fetchone():
                    raise sqlite3.IntegrityError('existing record')
                current = self.records()
                prepared = next((r['value'] for r in current if r['value']['dispatch_id'] == value['dispatch_id']
                                 and r['value']['kind'] == 'prepared'), value)
                read_journal(current + [record], prepared['destination'], value['at'])
                self.db.execute('INSERT INTO journal VALUES (?, ?)', (key, canonical(record)))
        except sqlite3.IntegrityError as exc:
            raise gate.GateError('JOURNAL_CONFLICT', 'record already exists; re-read before continuing') from exc
        saved = self.db.execute('SELECT record FROM journal WHERE key=?', (key,)).fetchone()
        require(saved and gate.loads(saved[0]) == record, 'journal readback failed')
        return record


class Dispatcher:
    def __init__(self, journal, destination, *, clock=None):
        self.journal, self.destination = journal, destination
        self.clock = clock or (lambda: datetime.now(timezone.utc).isoformat())

    def states(self, now):
        return read_journal(self.journal.records(), self.destination, now)

    def prepare(self, packet, delivered, quarantine, now, *, render):
        decision = plan(packet, delivered, quarantine, self.journal.records(), self.destination, now)
        if decision['status'] != 'READY':
            return decision
        # render must validate the final displayed events against these exact items.
        body, rendered_ids = render(deepcopy(decision['report_items']))
        require(rendered_ids == decision['item_ids'], 'renderer omitted/reordered evidence IDs')
        require(gate.MARKER not in body and gate.RECOVERY not in body,
                'compressed ledger belongs in storage, not the report body')
        value = {'version': VERSION, 'dispatch_id': decision['dispatch_id'], 'sequence': 0,
                 'previous': None, 'kind': 'prepared', 'at': now, 'destination': self.destination,
                 'source_packet': {k: deepcopy(packet[k]) for k in gate.DELIVERY_KEYS},
                 'item_ids': decision['item_ids'], 'body': body, 'rendered_ids': rendered_ids,
                 'payload_sha256': body_hash(body)}
        self.journal.append(value)  # commit AND exact readback before any send
        return decision

    def _append(self, state, kind, now, **fields):
        chain = state['chain']
        value = {'version': VERSION, 'dispatch_id': state['manifest']['dispatch_id'],
                 'sequence': len(chain), 'previous': chain[-1]['sha256'], 'kind': kind, 'at': now, **fields}
        return self.journal.append(value)

    def _observe(self, state, observation, transport, now):
        validate_observation(observation, state['manifest'], state['attempt'], now, provider=transport.provider)
        self._append(state, 'observation', now, provider=transport.provider, observation=deepcopy(observation))
        return self.states(now)[state['manifest']['dispatch_id']]['status']

    def _validate_send_scope(self, state, packet, delivered, quarantine, now):
        gate.validate_packet(packet, now)
        receipt = gate.persisted_receipt(delivered, now)
        blocked = set((receipt or {}).get('item_ids', []))
        for claim in quarantine:
            blocked.update(gate.visible_receipt(claim)['item_ids'])
        manifest = state['manifest']
        ids = set(manifest['item_ids'])
        require(not ids & blocked, 'prepared dispatch now covered or quarantined; do not resend')
        require(ids <= set(packet['acknowledgement_ids']), 'prepared dispatch no longer in current outbox')
        original = {i['id']: i for i in manifest['source_packet']['report_items']}
        require(all(i == original[i['id']] for i in packet['report_items'] if i['id'] in ids),
                'pending event changed after preparation')

    def send(self, did, transport, now, *, run_id, packet, delivered, quarantine):
        state = self.states(now)[did]
        if state['status'] != 'not_sent':
            return state['status']
        self._validate_send_scope(state, packet, delivered, quarantine, now)
        # Failures here are known BEFORE send. No attempt has been recorded.
        transport.preflight(deepcopy(state['manifest']))
        require(isinstance(run_id, str) and bool(run_id), 'actual run ID required')
        seq = len(state['chain'])
        self._append(state, 'attempt', now, attempt_id=gate.identity('attempt', did, seq), run_id=run_id)
        # From the persisted attempt onward, ANY exception is delivery-unknown.
        # A crash before the actual API call is conservatively unknown too.
        state = self.states(now)[did]
        try:
            observation = transport.send(deepcopy(state['manifest']), deepcopy(state['attempt']))
            return self._observe(state, observation, transport, self.clock())
        except Exception:
            return 'unknown'

    def handoff_final_response(self, did, now, *, run_id, packet, delivered, quarantine):
        """Persist uncertainty BEFORE returning bytes to the existing final response.

        This is the minimal production mode when no send API is exposed. The
        caller emits these exact bytes once. A completed run is never ingested
        as proof. A later invocation cannot re-emit an armed dispatch.
        """
        state = self.states(now)[did]
        if state['status'] != 'not_sent':
            return {'status': state['status'], 'dispatch_id': did, 'body': None}
        self._validate_send_scope(state, packet, delivered, quarantine, now)
        require(isinstance(run_id, str) and bool(run_id), 'actual run ID required')
        self._append(state, 'attempt', now,
                     attempt_id=gate.identity('attempt', did, len(state['chain'])), run_id=run_id)
        # Exact readback of the attempt is required before exposing bytes.
        armed = self.states(now)[did]
        require(armed['status'] == 'unknown', 'final-response handoff was not armed')
        return {'status': 'unknown', 'dispatch_id': did, 'body': armed['manifest']['body']}

    def reconcile(self, did, transport, now):
        state = self.states(now)[did]
        if state['status'] not in {'unknown', 'partial'}:
            return state['status']
        # Only a configured adapter may query. No API accepts caller-authored receipts.
        # A missing search hit or an unbound message is NOT proof of non-delivery.
        try:
            observation = transport.lookup(deepcopy(state['manifest']), deepcopy(state['attempt']))
            if observation is None:
                return state['status']
            return self._observe(state, observation, transport, self.clock())
        except Exception:
            return state['status']


class ChatGPTFinalResponseTransport:
    """The exposed production surface has neither send receipts nor bound lookup.

    Do not implement this by posting tests, fabricating run IDs, or treating a
    completed run / room message search / locally composed report as proof.
    """
    provider = 'chatgpt-final-response'

    def preflight(self, manifest):
        raise gate.GateError('TRANSPORT_UNAVAILABLE',
                            'production final-response adapter lacks trusted send/lookup binding')

    def lookup(self, manifest, attempt):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('packet', 'delivered', 'quarantine', 'journal'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--destination', required=True)
    parser.add_argument('--now', required=True)
    args = parser.parse_args(argv)
    try:
        read = lambda p: gate.loads(p.read_text(encoding='utf-8'))
        result = plan(read(args.packet), args.delivered.read_text(encoding='utf-8'),
                      read(args.quarantine), read(args.journal), args.destination, args.now)
        print(canonical(result))
        return 0
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(canonical({'status': getattr(exc, 'code', 'READ_FAILED'), 'detail': str(exc)}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
