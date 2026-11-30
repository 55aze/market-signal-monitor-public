"""Read back checkpoints; print only public-safe aggregate diagnostics."""
import json
import os
from collections import Counter
from pathlib import Path

import pandas as pd
from market_signal_monitor.notion import Notion
from market_signal_monitor.recovery_revisions import decode_recovery


class VerificationError(ValueError):
    """Fixed diagnostic categories, safe for public workflow logs."""


def _timestamp(value, *, nullable=False):
    if value is None and nullable:
        return None
    if value is None:
        raise VerificationError('Missing checkpoint timestamp')
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise VerificationError('Invalid checkpoint timestamp')
    return stamp


def verify_checkpoint(stream, props):
    """Verify processed and continuous checkpoints independently for recovery."""
    date = props['Continuous Through']['date']
    actual = _timestamp(date['start'] if date else None, nullable=True)
    latest = _timestamp(stream['latest_processed_bar'])
    freshness = stream.get('freshness', {})
    # A skipped stream reports the previous *continuous* checkpoint. Legacy
    # streams still require the original equality; do not relax their checks.
    if stream['status'] != 'fetched_and_computed' or 'processed_through' not in freshness:
        if actual != latest:
            raise VerificationError('Checkpoint readback mismatch')
        return
    expected_continuous = _timestamp(freshness['continuous_through'], nullable=True)
    if _timestamp(freshness['processed_through']) != latest:
        raise VerificationError('Report processed checkpoint mismatch')
    raw = ''.join(t.get('plain_text', t.get('text', {}).get('content', ''))
                  for t in props['Current Structure']['rich_text'])
    structure = json.loads(raw)
    envelope = structure['recovery']
    recovery = decode_recovery(envelope)
    if envelope.get('encoding') == 'json+zlib+base64-v1':
        for key in ('processed_through', 'continuous_through'):
            if _timestamp(envelope[key], nullable=True) != _timestamp(recovery[key], nullable=True):
                raise VerificationError('Recovery envelope checkpoint mismatch')
    if (_timestamp(recovery['processed_through']) != latest
            or _timestamp(structure['freshness']['processed_through']) != latest):
        raise VerificationError('Processed checkpoint readback mismatch')
    if (actual != expected_continuous
            or _timestamp(recovery['continuous_through'], nullable=True) != expected_continuous
            or _timestamp(structure['freshness']['continuous_through'], nullable=True) != expected_continuous
            or (actual is not None and actual > latest)):
        raise VerificationError('Continuous checkpoint readback mismatch')


def main():
    report = json.loads(Path('reports/scan.json').read_text())
    streams = report.get('streams', [])
    print(json.dumps({
        'status': report['status'], 'streams': len(streams),
        'stream_statuses': dict(Counter(s['status'] for s in streams)),
        'duration_seconds': report.get('duration_seconds'),
        'delivery_seconds': report.get('delivery_seconds'),
        'fetch_seconds': round(sum(s.get('fetch_seconds', 0) for s in streams), 3),
        'compute_seconds': round(sum(s.get('compute_seconds', 0) for s in streams), 3),
        'created': report.get('created'), 'existing': report.get('existing'),
        'errors': len(report.get('errors', [])),
        'error_kinds': dict(Counter(e.get('kind', 'unclassified') for e in report.get('errors', []))),
        'packet_diagnostics': report.get('packet_diagnostics'),
        'warning_kinds': dict(Counter(w.get('kind', 'other') for w in report.get('warnings', []))),
        'curve_timeframes': sorted(report.get('curve_latest', {})),
        'event_curve_statuses': dict(Counter(e.get('curve_status', 'missing') for e in report.get('events', []))),
        'AMZN_streams': {s['stream']: s['status'] for s in streams if s['stream'].startswith('AMZN:')},
    }))
    if report.get('mode') != 'live':
        return
    config = json.loads(Path('config/universe.json').read_text())
    expected = {f"{i['id']}:{tf}" for i in config['instruments']
                for tf in i.get('timeframes', config['timeframes'])}
    if {s['stream'] for s in streams} != expected or len(streams) != len(expected):
        raise VerificationError('Unexpected scan scope')
    n = config['notion']
    client = Notion(os.environ['NOTION_TOKEN'], n['events_data_source'], n['tickers_data_source'])
    rows = {}
    for row in client.query(n['status_data_source'], {'property': 'Stream', 'title': {'is_not_empty': True}}):
        props = row['properties']
        key = ''.join(t.get('plain_text', t.get('text', {}).get('content', '')) for t in props['Stream']['title'])
        if key not in expected:
            continue
        if key in rows:
            raise VerificationError('Duplicate status stream')
        rows[key] = props
    verified = 0
    for s in streams:
        if s['status'] not in ('fetched_and_computed', 'skipped_not_due'):
            continue
        if s['stream'] not in rows:
            raise VerificationError('Missing status stream')
        props = rows[s['stream']]
        verify_checkpoint(s, props)
        if s['status'] == 'fetched_and_computed':
            success = props['Last Success']['date']
            if not success or pd.Timestamp(success['start']) < pd.Timestamp(report['run_at']):
                raise VerificationError('Last Success did not advance')
            if props['Scan Status']['select']['name'] != 'Success':
                raise VerificationError('Stream write not successful')
        verified += 1
    print(json.dumps({'configured_streams': len(expected), 'notion_checkpoints_verified': verified}))
    if report.get('errors'):
        raise VerificationError('Scan reported errors')


if __name__ == '__main__':
    try:
        main()
    except VerificationError as exc:
        print('Verification failed:', str(exc))
        raise SystemExit(1)
    except Exception as exc:
        print('Verification failed:', type(exc).__name__)
        raise SystemExit(1)
