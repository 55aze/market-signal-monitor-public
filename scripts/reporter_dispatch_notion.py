"""Append-only journal in the EXISTING report data source, using its existing fields.

No schema, credential, notification, Packet-row or Engine State changes. This
adapter is opt-in and needs an independently enforced single-writer guard; Notion
has no unique constraints/CAS and cannot implement that guard itself.
"""
from copy import deepcopy
import reporter_dispatch as dispatch
import reporter_delivery as gate

PREFIX = 'Signal Dispatch v1 '


def text(prop):
    return ''.join(t.get('plain_text', t.get('text', {}).get('content', ''))
                   for t in prop['rich_text'])


def rich(value):
    return [{'type': 'text', 'text': {'content': value[n:n+1900]}}
            for n in range(0, len(value), 1900)]


class NotionJournal:
    def __init__(self, client, data_source, *, writer_guard=None):
        self.client, self.source, self.guard = client, data_source, writer_guard

    def preflight(self):
        props = self.client.request('GET', f'data_sources/{self.source}')['properties']
        for name, kind in {'Name': 'title', 'Packet': 'rich_text', 'Delivered IDs': 'rich_text'}.items():
            dispatch.require(props.get(name, {}).get('type') == kind, 'existing report schema differs')

    def _rows(self):
        # client.query must follow all pages (existing Notion client does).
        return list(self.client.query(self.source, {'property': 'Name', 'title': {'starts_with': PREFIX}}))

    def records(self):
        result = []
        for row in self._rows():
            props = row['properties']
            record = gate.loads(text(props['Packet']))
            value = dispatch.validate_record(record)
            name = ''.join(t.get('plain_text', t.get('text', {}).get('content', '')) for t in props['Name']['title'])
            dispatch.require(name == PREFIX + dispatch.record_key(value), 'journal title/key differs')
            dispatch.require(not text(props['Delivered IDs']), 'journal row is not the scanner receipt row')
            result.append(record)
        return result

    def append(self, value):
        dispatch.require(self.guard is not None, 'verified external single-writer guard required')
        record = {'value': deepcopy(value), 'sha256': dispatch.digest(value)}
        dispatch.validate_record(record)
        with self.guard:
            self.preflight()
            records = self.records()
            # Re-read under the guard; avoid clobbering a concurrent transition or
            # reserving the same pending ID in a differently sized batch.
            prepared = next((r['value'] for r in records if r['value']['dispatch_id'] == value['dispatch_id']
                             and r['value']['kind'] == 'prepared'), value)
            dispatch.read_journal(records + [record], prepared['destination'], value['at'])
            payload = {'parent': {'data_source_id': self.source}, 'properties': {
                'Name': {'title': rich(PREFIX + dispatch.record_key(value))},
                'Packet': {'rich_text': rich(dispatch.canonical(record))},
                'Delivered IDs': {'rich_text': []},
            }}
            # Never retry ambiguous POST. A later full query reconciles by key.
            created = self.client.request('POST', 'pages', payload)
            saved = self.client.request('GET', f"pages/{created['id']}")
            dispatch.require(gate.loads(text(saved['properties']['Packet'])) == record,
                             'journal create readback differs')
            readback = self.records()
            matches = [r for r in readback if dispatch.record_key(r['value']) == dispatch.record_key(value)]
            dispatch.require(matches == [record], 'journal key absent or duplicate after create')
        return record
