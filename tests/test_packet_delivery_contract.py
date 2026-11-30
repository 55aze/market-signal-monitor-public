"""Producer-to-fixed-reporter contract; synthetic fixtures, no market claims."""
from copy import deepcopy
import importlib.util
from pathlib import Path
import unittest

from market_signal_monitor.report_packet import packet
from market_signal_monitor.state_engine import identity, seed


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'reporter_delivery.py'
SPEC = importlib.util.spec_from_file_location('fixed_delivery_contract', SCRIPT)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

NOW = '2026-11-30T15:00:00+00:00'
QUALITY = 'observed_suffix_seed_agreement'


def pending_states(*, stored_line=False):
    states = []
    for index, ticker in enumerate(('SYNTH_RECOVERY', 'SYNTH_NORMAL')):
        state = seed({'Ticker': ticker})
        event = dict(id=identity('synthetic-raw-event', index), kind='RAW_SIGNAL',
                     ticker=ticker, origin_tf='30m', signal='Sell', price=100.25 + index,
                     value_unit='Price', bar_at='2026-11-30T14:00:00+00:00',
                     confirmed_at='2026-11-30T14:30:00+00:00',
                     at='2026-11-30T14:30:00+00:00', market_timezone='America/New_York')
        if index == 0:
            event.update(data_quality=QUALITY, historical_gap_present=True)
            if stored_line:
                event['line'] = 'old persisted rendering with data_quality=' + QUALITY
        state['pending'] = [event]
        states.append(state)
    return states


class ProducerDeliveryContractTests(unittest.TestCase):
    def render(self, states):
        return packet(states, now=NOW, since='2026-11-29T00:00:00+00:00',
                      signal_report=True)

    def test_recovery_quality_is_metadata_and_full_mixed_batch_validates(self):
        states = pending_states()
        before = deepcopy(states)
        data = self.render(states)
        gate.validate_packet(data, NOW)
        self.assertEqual(states, before)
        events = sorted((s['pending'][0] for s in states), key=lambda e: (e['at'], e['id']))
        self.assertEqual(data['acknowledgement_ids'], [e['id'] for e in events])
        self.assertEqual(data['packet_id'], identity('packet', sorted(e['id'] for e in events)))
        for item, event in zip(data['report_items'], events):
            for key in ('id', 'ticker', 'origin_tf', 'signal', 'price', 'value_unit',
                        'bar_at', 'confirmed_at', 'market_timezone'):
                self.assertEqual(item[key], event[key])
            self.assertNotIn('data_quality=', item['line'])
            if event.get('data_quality'):
                self.assertEqual(item['data_quality'], QUALITY)
                self.assertTrue(item['historical_gap_present'])
            else:
                self.assertNotIn('data_quality', item)

    def test_preexisting_outbox_is_rerendered_without_reidentifying_or_consuming_it(self):
        states = pending_states(stored_line=True)
        before = deepcopy(states)
        data = self.render(states)
        gate.validate_packet(data, NOW)
        self.assertEqual(data, self.render(pending_states()))
        self.assertEqual(states, before)
        self.assertEqual(sum(len(s['pending']) for s in states), 2)

    def test_fixed_parser_still_rejects_an_extra_line_suffix(self):
        data = self.render(pending_states())
        data['report_items'][0]['line'] += ' · data_quality=' + QUALITY
        with self.assertRaises(gate.GateError):
            gate.validate_packet(data, NOW)


if __name__ == '__main__':
    unittest.main()
