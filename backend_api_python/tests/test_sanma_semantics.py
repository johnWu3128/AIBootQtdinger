"""验证三马消息先后关系及叙述不交易，行情仅为隔离测试数据。@author wuyc"""
import tempfile
import time
import unittest
from pathlib import Path

from app.services.follow_trading.engine import FollowEngine
from app.services.follow_trading.parser import parse_message, link_sanma_context, signal_order
from app.services.follow_trading.store import Store, DEFAULTS
from app.services.follow_trading.replay import ReplaySimulation
from test_follow_trading import QuoteFixture
from test_history_replay import HistoricalFixture


OPENING = 'BTC 睡觉挂单空（17连胜）仓位思路强平控制在65000万及以上\n挂47000（头仓很激进小仓位容易被套）100倍2%保证金\n再挂48388 100倍3%保证金\n第一止盈（睡觉挂45688止盈）止盈70%移动保本\n第二止盈43888\n止损49000'
CONFIRM = '继续分批进场，两个点位，严格执行切勿扰乱军心。'
COMMENT = '周六睡醒发现BTC来了个死猫跳，三马哥真的无解我们昨天空单止盈点45688买入平空后BTC就进行了短线的拉升，难道我们的止盈点是被盯上了吗？只要三马哥大空头一平空就涨？\n这垃圾行情不会有单边上涨反弹就是空，我预计48388的第一个压力位都很难到达，更别提今天重回5万了，重回5万那就是再次吃大肉的机会。\nBTC日内的空头平空点位在46388~45688之间，预计会有一些宽幅震荡来操作，也是积累本金的快速捷径。\nETH太垃圾了每次涨到1500~1600之间都暴跌，我真害怕过一段时间到达3位数，记住了当我预判的点位必须要与我的策略相配合才能吃大肉。'


class SanmaSemanticsTests(unittest.TestCase):
    def test_original_attachment_has_two_entries_and_shared_protection(self):
        p = parse_message(OPENING, 'sanma')
        self.assertEqual(p['message_role'], 'opening')
        self.assertEqual([l['price'] for l in p['legs']], [47000, 48388])
        self.assertEqual([l['margin_pct'] for l in p['legs']], [2, 3])
        self.assertEqual(p['stop_loss'], 49000)
        self.assertEqual([t['price'] for t in p['take_profits']], [45688, 43888])

    def test_confirmation_does_not_create_trade_or_inherit_entry_legs(self):
        p = parse_message(CONFIRM, 'sanma')
        self.assertEqual((p['action'], p['message_role']), ('ignore', 'confirmation'))
        self.assertEqual(p['legs'], [])
        self.assertIsNone(p['stop_loss'])
        self.assertFalse(p['requires_review'])

    def test_full_commentary_and_old_profit_mentions_are_not_instructions(self):
        for text in (COMMENT, '昨天BTC开空47000，全部平仓，止盈50%仓位，今天复盘一下。', '到45688目标了'):
            with self.subTest(text=text[:20]):
                p = parse_message(text, 'sanma')
                self.assertEqual((p['action'], p['message_role']), ('ignore', 'commentary'))

    def test_explicit_new_change_is_not_hidden_by_confirmation_or_recap(self):
        p = parse_message('BTC 原计划不变，止损改为48000', 'sanma')
        self.assertEqual(p['action'], 'update')
        self.assertEqual(p['stop_loss'], 48000)
        self.assertEqual(parse_message('BTC 昨天的空单，现在全部平仓', 'sanma')['action'], 'close')

    def test_context_uses_earlier_plan_not_future_message(self):
        plans = [{'id': k, 'message_time': t, 'parsed': parse_message(OPENING, 'sanma')} for k,t in [('first',1),('future',200)]]
        p = link_sanma_context(parse_message(CONFIRM,'sanma'), plans, 100)
        self.assertEqual(p['context_signal_id'], 'first')
        self.assertNotIn('context_signal_id', link_sanma_context(parse_message(CONFIRM,'sanma'), plans, 100, 'future'))

    def test_replay_sorts_sent_times_and_does_not_change_orders_on_confirmation(self):
        signals = [{'id':k, 'text':text, 'message_time':ts, 'origin':'telegram_web'} for k,text,ts in [('open',OPENING,1),('confirm',CONFIRM,61),('comment',COMMENT,121)]]
        cfg = {**DEFAULTS,'slippage':0,'fee_rate':0,'max_leverage':5,'pending_ttl_seconds':3600}
        bars = HistoricalFixture({60:(46000,47000,46000,46900),120:(48000,48388,47001,48000),180:(48000,48000,47900,48000)})
        r = ReplaySimulation(cfg,0,240).run(list(reversed(signals)),'sanma','strict',bars)
        self.assertEqual(r['summary']['open'],1)
        self.assertEqual(r['summary']['closed'],0)
        self.assertEqual([f['price'] for f in r['positions'][0]['fills']],[47000,48388])
        messages = {m['signal_id']:m for m in r['messages']}
        self.assertEqual(messages['confirm']['context_signal_id'],'open')
        self.assertEqual(messages['comment']['status'],'observed')

    def test_live_ingest_confirmation_and_commentary_do_not_mutate_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = FollowEngine(Store(Path(directory)/'test.sqlite3'),QuoteFixture())
            engine.settings(1)
            source = 'channel:1:sanma'
            first = engine.ingest(1,source,'1','BTC 做空\n挂110\n再挂120\n止损130',origin='manual',timestamp=time.time()-5)
            with engine.store.tx() as db:
                before = [tuple(r) for r in db.execute("SELECT id,data FROM ft_objects WHERE kind IN ('order','position','wallet','receipt') ORDER BY id")]
            for mid,text in [('2',CONFIRM),('3',COMMENT)]:
                item = engine.ingest(1,source,mid,text,origin='manual')
                self.assertEqual(item['parsed']['action'],'ignore')
                self.assertEqual(item['parsed']['context_signal_id'], first['id'])
            with engine.store.tx() as db:
                after = [tuple(r) for r in db.execute("SELECT id,data FROM ft_objects WHERE kind IN ('order','position','wallet','receipt') ORDER BY id")]
            self.assertEqual(before,after)
            self.assertEqual(len(engine.state(1)['orders']),2)

    def test_late_trading_message_cannot_override_newer_instruction(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = FollowEngine(Store(Path(directory)/'test.sqlite3'),QuoteFixture())
            engine.settings(1)
            now = time.time()
            engine.ingest(1,'channel:1:sanma','new','BTC 做空\n市价进场100\n止损110',origin='manual',timestamp=now)
            late = engine.ingest(1,'channel:1:sanma','late','BTC 全部平仓',origin='manual',timestamp=now-2)
            self.assertEqual(late['status'],'review')
            self.assertIn('乱序',late['reason'])
            self.assertEqual(engine.state(1)['positions'][0]['status'],'open')

    def test_repeated_full_pending_plan_is_confirmation_not_two_more_orders(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = FollowEngine(Store(Path(directory)/'test.sqlite3'),QuoteFixture())
            engine.settings(1)
            text = 'BTC 做空\n挂110\n再挂120\n止损130'
            first = engine.ingest(1,'channel:1:sanma','first',text,origin='manual',timestamp=time.time()-3)
            repeat = engine.ingest(1,'channel:1:sanma','repeat',text,origin='manual')
            self.assertEqual(repeat['parsed']['message_role'],'confirmation')
            self.assertEqual(repeat['parsed']['context_signal_id'],first['id'])
            self.assertEqual(len(engine.state(1)['orders']),2)

    def test_management_after_confirmation_still_reduces_amends_and_closes(self):
        with tempfile.TemporaryDirectory() as directory:
            market = QuoteFixture()
            engine = FollowEngine(Store(Path(directory)/'test.sqlite3'),market)
            engine.settings(1)
            source = 'channel:1:sanma'
            engine.ingest(1,source,'open','BTC 做空\n市价进场100\n止损110',origin='manual')
            engine.ingest(1,source,'confirm',CONFIRM,origin='manual')
            market.price = 90
            engine.ingest(1,source,'reduce','BTC 止盈50%仓位',origin='manual')
            engine.ingest(1,source,'update','BTC 原计划不变，止损改为95',origin='manual')
            state = engine.state(1)
            self.assertEqual(state['positions'][0]['stop_loss'],95)
            self.assertEqual(len(state['fills']),1)
            engine.ingest(1,source,'close','BTC 全部平仓',origin='manual')
            self.assertEqual(engine.state(1)['statistics'][0]['closed'],1)

    def test_confirmation_does_not_link_other_teacher_and_sanma_is_first(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = FollowEngine(Store(Path(directory)/'test.sqlite3'),QuoteFixture())
            engine.settings(1)
            other = engine.save_channel(1,{'title':'其他老师','parser':'sanma'})
            engine.ingest(1,other['id'],'open',OPENING,origin='manual',historical=True,timestamp=time.time()-10)
            item = engine.ingest(1,'channel:1:sanma','confirm',CONFIRM,origin='manual')
            self.assertNotIn('context_signal_id',item['parsed'])
            self.assertEqual(engine.state(1)['channels'][0]['id'],'channel:1:sanma')

    def test_same_timestamp_uses_original_message_sequence(self):
        earlier = {'id':'z-hash','message_time':100,'message_id':'web:-123:9'}
        later = {'id':'a-hash','message_time':100,'message_id':'web:-123:10'}
        self.assertEqual(sorted([later,earlier], key=signal_order),[earlier,later])

    def test_observation_cannot_be_converted_to_trade_through_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = FollowEngine(Store(Path(directory)/'test.sqlite3'),QuoteFixture())
            engine.settings(1)
            for mid,text in [('confirm',CONFIRM),('comment',COMMENT)]:
                signal = engine.ingest(1,'channel:1:sanma',mid,text,origin='manual')
                with self.assertRaisesRegex(ValueError,'只展示说明'):
                    engine.execute(1,signal['id'],approved={'action':'open','symbol':'BTC-USDT-SWAP','side':'short','legs':[{'kind':'market'}]})
            self.assertEqual(engine.state(1)['orders'],[])


if __name__ == '__main__':
    unittest.main()
