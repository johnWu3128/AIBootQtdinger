"""验证历史回放不偷看未来、不混账及完整交易胜率。 @author wuyc"""
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.services.follow_trading.store import Store, DEFAULTS
from app.services.follow_trading.engine import FollowEngine
from app.services.follow_trading.replay import ReplaySimulation, ReplayManager, replay_plan, minute_after
from app.services.follow_trading.history import HistoryMarket


class HistoricalFixture:
    """仅测试注入的确定性分钟行情。 @author wuyc"""
    def __init__(self, bars):
        self.bars = bars
        self.market = self
    def instrument(self, symbol):
        return {'quantum': .001, 'minimum': .001}
    def candles(self, symbol, start, end):
        return [(t, *self.bars.get(t, (100,100,100,100))) for t in range(start,end,60)]


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.config = {**DEFAULTS, 'slippage':0, 'fee_rate':0, 'margin_pct':2, 'max_exposure_pct':30, 'max_leverage':5}
    def signal(self, text, ts=1, sid='a'):
        return {'id':sid, 'text':text, 'message_time':ts, 'origin':'telegram_web'}
    def run_sim(self, signals, bars=None, end=240, policy='equal'):
        return ReplaySimulation(self.config,0,end).run(signals,'auto',policy,HistoricalFixture(bars or {}))
    def test_two_entries_shared_targets_and_complete_cycle(self):
        signal=self.signal('BTC 做空\n挂100 5倍 2%保证金\n再挂110 5倍 3%保证金\n第一止盈90\n第二止盈80\n止损120')
        result=self.run_sim([signal],{60:(100,100,99,100),120:(105,110,100,110),180:(85,90,79,80)})
        self.assertEqual(result['summary']['closed'],1)
        cycle=result['cycles'][0]
        self.assertEqual([f['price'] for f in cycle['fills'] if f['action']=='open'],[100,110])
        self.assertEqual(len([f for f in cycle['fills'] if f['action']=='close']),2)
        self.assertEqual(result['summary']['win_rate'],100)
        self.assertAlmostEqual(result['summary']['equity'],10000+cycle['net_pnl'])
    def test_stop_has_priority_over_target_and_loss_counted(self):
        r=self.run_sim([self.signal('BTC 做空\n挂100 5倍 2%保证金\n止损110\n第一止盈90')],{60:(100,111,89,100)})
        self.assertEqual(r['summary']['losses'],1)
        self.assertEqual(r['summary']['win_rate'],0)
        self.assertEqual(r['cycles'][0]['ambiguous_bars'],1)
    def test_no_price_before_message_and_next_minute_only(self):
        r=self.run_sim([self.signal('BTC 做空\n挂110\n止损120',ts=65)],{60:(100,115,90,100)})
        self.assertEqual(minute_after(60),120)
        self.assertFalse(r['cycles']);self.assertEqual(r['summary']['pending'],1)
    def test_limit_fill_cannot_take_earlier_same_minute_profit(self):
        r=self.run_sim([self.signal('BTC 做空\n挂110\n第一止盈90\n止损120')],{60:(100,111,89,100)},end=120)
        self.assertEqual(r['summary']['open'],1);self.assertEqual(r['summary']['closed'],0)
    def test_partial_close_does_not_count_as_completed_trade(self):
        r=self.run_sim([self.signal('BTC 做空\n市价进场 100\n止损120'),self.signal('BTC 止盈50%仓位',61,'b')],{120:(90,90,90,90)})
        self.assertEqual(r['summary']['closed'],0);self.assertIsNone(r['summary']['win_rate'])
        self.assertEqual(r['summary']['open'],1)
    def test_fees_can_make_flat_price_trade_a_loss(self):
        self.config['fee_rate']=.0005
        r=self.run_sim([self.signal('BTC 做空\n市价进场 100\n止损120'),self.signal('BTC 全部平仓',61,'b')])
        self.assertEqual(r['summary']['losses'],1)
        self.assertAlmostEqual(r['summary']['net_pnl'],-r['summary']['fees'])
    def test_add_without_open_is_excluded(self):
        r=self.run_sim([self.signal('加仓：BTCUSDT 永续·做空\n【原仓位】10\n【加仓量】5')])
        self.assertEqual(r['summary']['excluded'],1);self.assertEqual(r['summary']['closed'],0)
    def test_duplicate_unfilled_plan_does_not_create_extra_entries(self):
        text='BTC 做空\n挂110\n止损120'
        r=self.run_sim([self.signal(text),self.signal(text,61,'b')])
        self.assertEqual(r['summary']['pending'],1);self.assertEqual(r['summary']['excluded'],0)
        self.assertEqual(r['messages'][1]['message_role'],'confirmation')
    def test_full_close_cancels_not_yet_filled_entries(self):
        r=self.run_sim([self.signal('BTC 做空\n挂110\n止损120'),self.signal('BTC 全部平仓',61,'b')],{180:(110,111,109,110)})
        self.assertEqual(r['summary']['pending'],0);self.assertEqual(r['summary']['closed'],0)
    def test_wins_losses_and_flat_all_form_the_denominator(self):
        opening='BTC 做空\n市价进场 100\n止损120'
        signals=[self.signal(opening,1,'a'),self.signal('BTC 全部平仓',61,'b'),self.signal(opening,121,'c'),
                 self.signal('BTC 全部平仓',181,'d'),self.signal(opening,241,'e'),self.signal('BTC 全部平仓',301,'f')]
        r=self.run_sim(signals,{120:(90,90,90,90),240:(110,110,110,110)},end=420)
        self.assertEqual((r['summary']['wins'],r['summary']['losses'],r['summary']['flat']),(1,1,1))
        self.assertAlmostEqual(r['summary']['win_rate'],100/3)
    def test_expired_limit_is_not_a_losing_trade(self):
        self.config['pending_ttl_seconds']=60
        r=self.run_sim([self.signal('BTC 做空\n挂110\n止损120')])
        self.assertEqual(r['messages'][0]['status'],'unfilled');self.assertEqual(r['summary']['closed'],0)
    def test_edited_message_not_used_with_hindsight(self):
        s=self.signal('BTC 做空\n挂100\n止损110');s['revisions']=[{'text':'old'}]
        r=self.run_sim([s]);self.assertEqual(r['summary']['excluded'],1)
    def test_strict_policy_does_not_invent_target_fractions(self):
        r=self.run_sim([self.signal('BTC 做空\n挂100\n第一止盈90\n第二止盈80\n止损110')],policy='strict')
        self.assertEqual(r['summary']['excluded'],1)
    def test_explicit_seventy_percent_and_breakeven(self):
        p=replay_plan(self.signal('BTC 睡觉挂单空\n挂47000 100倍 2%保证金\n再挂48388 100倍 3%保证金\n第一止盈（睡觉挂45688止盈） 止盈70%移动保本\n第二止盈43888\n止损49000'),'sanma','strict')
        self.assertEqual(len(p['legs']),2);self.assertEqual([t['fraction'] for t in p['take_profits']],[.7,1])
        self.assertTrue(p['breakeven_after_tp'])
    def test_market_near_price_head_and_second_limit(self):
        p=replay_plan(self.signal('BTC 做空\n46900附近市价格直接空 100倍 2%保证金\n再挂48388 100倍 3%保证金\n止损49000'),'sanma','strict')
        self.assertEqual([t['kind'] for t in p['legs']],['market','limit'])
    def test_conditional_alternative_and_past_recap_excluded(self):
        self.assertEqual(self.run_sim([self.signal('BTC 做空\n挂100\n第一止盈90或者85\n止损110')])['summary']['excluded'],1)
        recap = self.run_sim([self.signal('昨天BTC全部平仓，当时清仓了')])
        self.assertEqual(recap['messages'][0]['message_role'], 'commentary')
        self.assertEqual(recap['messages'][0]['status'], 'observed')
        self.assertEqual(recap['summary']['closed'], 0)
    def test_market_gap_is_excluded_not_replaced_by_latest_quote(self):
        h=HistoricalFixture({});h.candles=lambda *a: (_ for _ in ()).throw(ValueError('行情有缺口'))
        r=ReplaySimulation(self.config,0,240).run([self.signal('BTC 做空\n挂100\n止损110')],'auto','strict',h)
        self.assertEqual(r['summary']['excluded'],1);self.assertFalse(r['cycles'])
    def test_new_aoying_open_and_size_delta_formats(self):
        p=replay_plan(self.signal('🔴熬鹰开新仓了\n【币种】：BTCUSDT\n【方向】：做空\n【持仓量】：3'),'aoying','strict')
        self.assertEqual(p['action'],'open')
        p=replay_plan(self.signal('📉 减仓 · BTCUSDT 永续 · 做空\n【原仓位】：10 → 【现仓位】：5'),'aoying','strict')
        self.assertEqual(p['action'],'reduce');self.assertEqual(p['fraction'],.5)
    def test_replay_writes_only_own_replay_record_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine=FollowEngine(Store(Path(tmp)/'ledger.db'));engine.settings(1)
            with engine.store.tx() as db:
                engine.store.put(db,1,'signal',{**self.signal('BTC 做空\n挂100\n止损110',int(time.time())-3600),'source_id':'channel:1:sanma','status':'historical'})
                before=[tuple(r) for r in db.execute("SELECT * FROM ft_objects WHERE kind!='replay'")]
            manager=ReplayManager(engine,HistoricalFixture({}))
            with patch('app.services.follow_trading.replay.threading.Thread') as thread:
                result=manager.start(1,{'source_id':'channel:1:sanma','auto_refresh':False})
                args=thread.call_args.kwargs['args'];manager._work(*args)
            with engine.store.tx() as db:
                after=[tuple(r) for r in db.execute("SELECT * FROM ft_objects WHERE kind!='replay'")]
            self.assertEqual(before,after);self.assertEqual(manager.state(1)[0]['status'],'completed');self.assertFalse(manager.state(2))
            with self.assertRaises(ValueError):manager.start(2,{'source_id':'channel:1:sanma'})
    def test_history_fetch_accepts_only_confirmed_complete_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            history=HistoryMarket(HistoricalFixture({}),Path(tmp)/'test.db')
            row=['60000','100','101','99','100','1','1','1','1']
            response=SimpleNamespace(raise_for_status=lambda:None,json=lambda:{'code':'0','data':[row]})
            with patch('app.services.follow_trading.history.requests.get',return_value=response) as request:
                self.assertEqual(history.candles('BTC-USDT-SWAP',60,120),[(60,100,101,99,100)])
                history.candles('BTC-USDT-SWAP',60,120);self.assertEqual(request.call_count,1)
            with patch('app.services.follow_trading.history.requests.get',return_value=SimpleNamespace(raise_for_status=lambda:None,json=lambda:{'code':'0','data':[['120000','100','101','99','100','1','1','1','0']]})):
                with self.assertRaises(ValueError):history.candles('BTC-USDT-SWAP',120,180)

    def test_job_selects_message_time_window_before_limit_and_ignores_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine=FollowEngine(Store(Path(tmp)/'ledger.db'));engine.settings(1)
            now=int(time.time())
            with engine.store.tx() as db:
                for sid,at,origin in [('in',now-3600,'telegram_web'),('old',now-10*86400,'telegram_web'),('manual',now-3600,'manual')]:
                    engine.store.put(db,1,'signal',{**self.signal('BTC 做空\n挂100\n止损110',at,sid),'source_id':'channel:1:sanma','origin':origin,'status':'historical'})
            with patch('app.services.follow_trading.replay.threading.Thread') as thread:
                ReplayManager(engine).start(1,{'source_id':'channel:1:sanma','days':7,'auto_refresh':False})
                self.assertEqual([s['id'] for s in thread.call_args.kwargs['args'][3]],['in'])


if __name__ == '__main__':
    unittest.main()
