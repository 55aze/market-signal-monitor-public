import copy
import unittest
from market_signal_monitor.report_packet import packet
from market_signal_monitor.state_engine import seed, identity, acknowledge

NOW='2026-12-25T00:00:00Z'
SINCE='2026-12-24T00:00:00Z'
def item(ticker, bar, confirm, n, tf='30m', direction='Sell'):
    return dict(id=identity('fixture',n), kind='RAW_SIGNAL', ticker=ticker,
        origin_tf=tf, signal=direction, price=100.0, value_unit='Price',
        at=confirm, bar_at=bar, confirmed_at=confirm, market_timezone='UTC')
def build(rows, max_items=100):
    state=seed({'Ticker':'TEST'})
    state['pending']=rows
    base=copy.deepcopy(state)
    data=packet([state], now=NOW, since=SINCE, signal_report=True, max_items=max_items,
                operational_errors=[{'kind':'provider_fetch'}], coverage='complete')
    assert state==base
    return state,data

class TerminalConfirmationTests(unittest.TestCase):
    def setUp(self):
        prev='2026-12-24T17:30:00Z'; close='2026-12-24T18:00:00Z'
        self.pair=item('SPX',prev,close,1)
        self.terminal=item('SPX',close,close,2)
        self.unrelated=item('SPY',prev,close,3)
        self.different_tf=item('SPX','2026-12-24T14:30:00Z',close,4,'4H')
        self.different_time=item('SPX','2026-12-24T17:00:00Z',prev,5)
    def test_only_ambiguous_stream_boundary_held(self):
        state,p=build([self.terminal,self.pair,self.unrelated,self.different_tf,self.different_time])
        self.assertEqual(set(p['acknowledgement_ids']),{x['id'] for x in [self.unrelated,self.different_tf,self.different_time]})
        self.assertEqual(p['batch']['total_pending'],5)
        self.assertEqual(p['batch']['held_confirmation_count'],2)
        self.assertEqual(p['batch']['remaining'],2)
        self.assertEqual(p['operational_errors'][0]['kind'],'signal_confirmation_hold')
        self.assertEqual({i['id'] for i in p['operational_errors'][0]['items']},{self.pair['id'],self.terminal['id']})
        self.assertEqual([i['id'] for i in acknowledge(state,p['acknowledgement_ids'],confirmed_at=NOW)['pending']], [self.terminal['id'],self.pair['id']])
    def test_holds_only_do_not_look_like_zero_pending(self):
        _,p=build([self.terminal,self.pair])
        self.assertEqual(p['acknowledgement_ids'],[])
        self.assertEqual(p['batch']['remaining'],2)
        self.assertTrue(p['should_report'])
    def test_unpaired_valid_signal_not_held(self):
        _,p=build([self.pair])
        self.assertEqual(p['acknowledgement_ids'],[self.pair['id']])
        self.assertNotIn('held_confirmation_count',p['batch'])
    def test_holds_do_not_consume_budget(self):
        _,p=build([self.pair,self.terminal,self.unrelated],max_items=1)
        self.assertEqual(p['acknowledgement_ids'],[self.unrelated['id']])
        self.assertEqual(p['batch']['remaining'],2)
    def test_future_reversed_and_unreadable_time(self):
        rows=[item('A','2026-12-25T00:00:00Z','2026-12-25T00:30:00Z',11),
              item('B','2026-12-24T18:30:00Z','2026-12-24T18:00:00Z',12),
              item('C','garbled','2026-12-24T18:00:00Z',13),self.unrelated]
        _,p=build(rows)
        self.assertEqual(p['acknowledgement_ids'],[self.unrelated['id']])
        self.assertEqual(p['batch']['held_confirmation_count'],3)
    def test_held_signal_not_in_watch_context_or_current_structure(self):
        close=self.terminal['confirmed_at']
        s=seed({'Ticker':'SPX'})
        s['pending']=[self.pair,self.terminal]
        s['lineage']=[{'event_id':'weekly', 'timeframe':'1W','signal':'Bottom',
                       'timestamp':'2026-12-21T14:30:00Z','confirmation_at':close},
                      {'event_id':'conflict','timeframe':'30m','signal':'Sell',
                       'timestamp':self.pair['bar_at'],'confirmation_at':close}]
        s['structures']['30m']={'timestamp':close,'confirmed_at':close}
        s.setdefault('coverage',{})['30m']={'status':'current','expected_latest':close}
        p=packet([s],now=NOW,since=SINCE,signal_report=True,
                 instruments=[{'id':'SPX','exchange':'SP','symbol':'SPX'}])
        row=p['watch_context']['rows'][0]
        self.assertEqual(row['cells']['30m']['signals'],[])
        self.assertEqual(row['cells']['30m']['freshness'],'unverified_or_stale')
        self.assertEqual(row['cells']['1W']['signals'][0]['signal'],'Bottom')
