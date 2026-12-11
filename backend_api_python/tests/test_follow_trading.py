"""验证附件语义、账本守恒、去重和真实执行边界。@author wuyc"""
import concurrent.futures
import asyncio
from datetime import datetime
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from zoneinfo import ZoneInfo

os.environ.setdefault('SECRET_KEY', 'follow-test-secret-only')
os.environ['FOLLOW_WORKER_ENABLED'] = 'false'

from app.services.follow_trading.store import Store
from app.services.follow_trading.engine import FollowEngine, validate_plan, stable_id
from app.services.follow_trading.parser import parse_message


class QuoteFixture:
    """确定性行情只在测试进程注入，不提供任何生产改价接口。"""
    def __init__(self):
        self.price = 100.0
    def quote(self, symbol):
        return {'symbol': symbol, 'last': self.price, 'bid': self.price, 'ask': self.price,
                'timestamp': time.time(), 'quantum': .001, 'minimum': .001,
                'contract_value': .01, 'lot_size': .1, 'source': 'test-fixture'}


class FollowTests(unittest.TestCase):
    """各测试使用临时账本，绝不触及用户账户或正式资金。"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.market = QuoteFixture()
        self.engine = FollowEngine(Store(Path(self.tmp.name) / 'test.sqlite3'), self.market)
        self.engine.settings(1)
        self.source = 'channel:1:sanma'
        self.engine.save_settings(1, {'slippage': 0})
    def tearDown(self):
        self.tmp.cleanup()
    def ingest(self, text, mid='1', **kwargs):
        return self.engine.ingest(1, self.source, mid, text, origin='manual', **kwargs)
    def opening(self, mid='open'):
        return self.ingest('BTC 做空\n市价进场 100 5倍 2%保证金\n止损110', mid)
    def objects(self, kind, **kwargs):
        with self.engine.store.tx() as db:
            return self.engine.store.list(db, 1, kind, **kwargs)

    def test_attachment_aoying_does_not_trade_snapshot_symbols(self):
        text = '加仓：BTCUSDT 永续·做空\n【加仓量】29.3 BTC\n【原仓位】88.962 BTC →【现仓位】118.26 BTC\n【本次加仓均价】48,562.07 USDT\n当前持仓·2个\nBTCUSDT·空\n【持仓量】118.26 BTC ·【持仓均价】48,516.87 USDT\nXAUUSDT·空\n【持仓量】1,650.94 XAU ·【持仓均价】3,774.70 USDT'
        p = parse_message(text, 'aoying')
        self.assertEqual(p['action'], 'add')
        self.assertEqual(p['symbol'], 'BTC-USDT-SWAP')
        self.assertAlmostEqual(p['fraction'], 29.3 / 88.962)
        self.assertEqual(len(p['snapshot']), 2)
        self.assertEqual(p['legs'][0]['price'], 48562.07)

    def test_dynamic_source_name_binding_and_rename_preserves_identity(self):
        source = self.engine.save_channel(1, {'title': '第三位老师', 'parser': 'auto'})
        self.assertEqual(source['parser'], 'auto')
        bound = self.engine.save_channel(1, {'id': source['id'], 'entity_id': '-1001234567890', 'enabled': True})
        renamed = self.engine.save_channel(1, {'id': source['id'], 'title': '老师新名字'})
        self.assertEqual(bound['id'], renamed['id'])
        self.assertEqual(bound['created_at'], renamed['created_at'])
        with self.assertRaises(ValueError):
            self.engine.save_channel(1, {'title': '重复窗口', 'entity_id': '-1001234567890'})
        with self.assertRaises(ValueError):
            self.engine.save_channel(1, {'title': '重复数字别名', 'entity_id': '-01001234567890'})
        with self.assertRaises(ValueError):
            self.engine.save_channel(1, {'id': source['id'], 'entity_id': '1234'})
        with self.assertRaises(ValueError):
            self.engine.save_channel(2, {'id': source['id'], 'title': '跨用户'})

    def test_auto_parser_recognizes_both_message_formats(self):
        p = parse_message('开仓：BTCUSDT 永续·做空\n【开仓量】1 BTC\n【本次开仓均价】100 USDT', 'auto')
        self.assertEqual(p['action'], 'open')
        self.assertEqual(p['legs'][0]['price'], 100)
        self.assertEqual(parse_message('ETH 止盈50%仓位', 'auto')['action'], 'reduce')

    def telegram_manager(self):
        """隔离网络与后台线程，只验证授权数据和消息游标语义。@author wuyc"""
        from app.services.follow_trading.telegram_client import TelegramManager
        manager = TelegramManager.__new__(TelegramManager)
        manager.engine, manager.store = self.engine, self.engine.store
        manager.clients, manager.states, manager.client_locks = {}, {}, {}
        return manager

    def test_telegram_private_config_encrypted_and_not_returned(self):
        manager = self.telegram_manager()
        secret = '0123456789abcdef' * 2
        status = manager.configure(1, 12345, secret)
        self.assertTrue(status['configured'])
        self.assertNotIn(secret, str(status))
        self.assertNotIn(secret.encode(), self.engine.store.path.read_bytes())
        self.assertEqual(manager._private(1)['api_hash'], secret)
        with self.assertRaises(ValueError):
            manager._private(2)

    def test_telegram_dialogs_include_channel_group_and_private_names(self):
        from unittest.mock import AsyncMock, Mock
        manager = self.telegram_manager()
        client = Mock()
        client.is_user_authorized = AsyncMock(return_value=True)
        async def dialogs(**kwargs):
            for i, kind in enumerate(['channel', 'group', 'user']):
                yield SimpleNamespace(id=i+1, title='同名老师', entity=SimpleNamespace(is_self=False),
                                      is_channel=kind=='channel', is_group=kind=='group')
        client.iter_dialogs = dialogs
        manager._client = AsyncMock(return_value=client)
        result = asyncio.run(manager.dialogs(1))
        self.assertEqual([d['type'] for d in result], ['channel', 'group', 'user'])
        self.assertEqual(len(set(d['id'] for d in result)), 3)

    def test_telegram_first_sync_observes_and_new_incoming_only_trades(self):
        from unittest.mock import AsyncMock, Mock
        manager = self.telegram_manager()
        source = self.engine.save_channel(1, {'title': '私聊老师', 'entity_id': '123456', 'enabled': True})
        client = Mock()
        client.get_entity = AsyncMock(return_value=SimpleNamespace(broadcast=False))
        def message(mid, out=False):
            return SimpleNamespace(id=mid, out=out, date=datetime.now(ZoneInfo('UTC')), message='BTC 做空\n市价进场100 5倍2%保证金\n止损110', media=None, edit_date=None)
        client.get_messages = AsyncMock(return_value=[message(1)])
        asyncio.run(manager._poll_channel(1, client, source))
        self.assertEqual(len(self.objects('position')), 0)
        self.assertEqual(self.objects('signal')[0]['status'], 'historical')
        source = self.objects('channel', source_id=None)[0]
        self.assertEqual(source['cursor'], 1)
        async def new_messages(*args, **kwargs):
            yield message(2)
            yield message(3, out=True)
        client.iter_messages = new_messages
        client.get_messages = AsyncMock(return_value=[])
        asyncio.run(manager._poll_channel(1, client, source))
        self.assertEqual(len(self.objects('position')), 1)
        self.assertEqual(len(self.objects('signal')), 2)
        self.assertEqual(self.objects('channel')[0]['cursor'], 3)

    def test_live_partial_fills_final_fee_and_protective_close_are_idempotent(self):
        from app.services.follow_trading.live import reconcile_order, reconcile_protection
        from unittest.mock import Mock
        parent = {'id': 'live-test-order', 'source_id': self.source, 'mode': 'live', 'symbol': 'BTC-USDT-SWAP',
                  'side': 'short', 'action': 'open', 'kind': 'market', 'position_id': 'live-test-position',
                  'contract_value': .01, 'credential_id': 1, 'leverage': 5, 'stop_loss': 110,
                  'take_profits': [], 'applied_quantity': 0., 'applied_notional': 0., 'applied_fee': 0.,
                  'status': 'unknown', 'stop_algo_id': 'owned-stop'}
        with self.engine.store.tx() as db:
            self.engine.store.put(db, 1, 'order', parent)
        client = Mock()
        client.get_order.return_value = {'accFillSz': '500', 'avgPx': '100', 'fee': '-0.25', 'feeCcy': 'USDT', 'state': 'partially_filled'}
        reconcile_order(self.engine, 1, parent['id'], client)
        reconcile_order(self.engine, 1, parent['id'], client)
        self.assertEqual(self.objects('position', mode='live')[0]['quantity'], 5)
        client.get_order.return_value = {'accFillSz': '1000', 'avgPx': '101', 'fee': '-0.5', 'feeCcy': 'USDT', 'state': 'filled'}
        reconcile_order(self.engine, 1, parent['id'], client)
        client.get_order.return_value['fee'] = '-0.6'
        reconcile_order(self.engine, 1, parent['id'], client)
        position = self.objects('position', mode='live')[0]
        self.assertEqual(position['quantity'], 10)
        self.assertAlmostEqual(position['fees'], .6)
        client._signed_request.return_value = {'data': [{'instId': 'BTC-USDT-SWAP', 'algoClOrdId': 'owned-stop', 'state': 'effective', 'ordIdList': ['protective-123']}]}
        client.get_order.return_value = {'accFillSz': '1000', 'avgPx': '110', 'fee': '-0.55', 'feeCcy': 'USDT', 'state': 'filled'}
        reconcile_protection(self.engine, 1, position, client)
        reconcile_protection(self.engine, 1, position, client)
        cycles = self.objects('cycle', mode='live')
        self.assertEqual(len(cycles), 1)
        self.assertAlmostEqual(cycles[0]['net_pnl'], -91.15)
        self.assertEqual(len(self.objects('fill', mode='live')), 1)
        self.assertEqual(self.objects('position', mode='live')[0]['status'], 'closed')

    def test_live_unknown_submission_retries_do_not_resubmit(self):
        from app.services.follow_trading.live import execute_live
        from unittest.mock import Mock
        signal = self.opening()
        client = Mock()
        client.get_positions.return_value = {'data': []}
        client.get_order.return_value = {}
        client._signed_request.side_effect = lambda method, path, **kwargs: {'data': []} if method == 'GET' else (_ for _ in ()).throw(TimeoutError())
        cfg = {**self.engine.settings(1), 'live_enabled': True}
        with patch('app.services.follow_trading.live._context', return_value=(cfg, {}, client, {'credential_id': 1})):
            self.engine.save_settings(1, {'paused': False})
            with self.engine.store.tx() as db:
                saved = self.engine.store.settings(db, 1)
                saved.update(id='config:1', live_enabled=True)
                self.engine.store.put(db, 1, 'config', saved)
            for _ in range(2):
                execute_live(self.engine, 1, signal['id'], signal['parsed'], self.market.quote('BTC-USDT-SWAP'))
        posts = [c for c in client._signed_request.call_args_list if c.args[0] == 'POST']
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.objects('order', mode='live')[0]['status'], 'unknown')

    def test_attachment_sanma_requires_review_of_ambiguous_targets(self):
        p = parse_message('撤掉所有挂单包括，做空分批比特币进场\nBTC做空（策略8连胜了）强平控制在65000及以上\n47800附近市价进 100倍 2%保证金\n再挂49588 100倍3%保证金\n第一止盈（睡觉挂46188全止盈或者46888平一波）\n第二止盈45288\n第三止盈44188\n止损51000')
        self.assertTrue(p['requires_review'])
        self.assertEqual([x['price'] for x in p['legs']], [47800, 49588])
        self.assertEqual(p['stop_loss'], 51000)
        self.assertTrue(p['cancel_pending'])

    def test_attachment_partial_profit_is_not_new_short(self):
        p = parse_message('ETH在1500提前布局做空单，目前利润180%，止盈50%仓位利润。 #ETH')
        self.assertEqual(p['action'], 'reduce')
        self.assertEqual(p['fraction'], .5)
        self.assertEqual(p['symbol'], 'ETH-USDT-SWAP')

    def staged_short_message(self):
        """复现首档只有“挂”且附带头仓风险说明的原始消息。@author wuyc"""
        return ('BTC 睡觉挂单空 （17连胜） 仓位思路强平控制在65000万及以上\n'
                '挂47000（头仓很激进小仓位容易被套）100倍2%保证金\n'
                '再挂48388 100倍3%保证金\n'
                '第一止盈 （睡觉挂45688止盈） 止盈70%移动保本\n'
                '第二止盈 43888\n止损49000')

    def test_first_hang_entry_and_second_entry_share_targets(self):
        """两档入场保留各自比例，不将止盈行的“挂”误作开仓。@author wuyc"""
        p = parse_message(self.staged_short_message())
        self.assertEqual(p['action'], 'open')
        self.assertEqual(p['side'], 'short')
        self.assertEqual(p['legs'], [
            {'kind': 'limit', 'price': 47000, 'margin_pct': 2, 'leverage': 100},
            {'kind': 'limit', 'price': 48388, 'margin_pct': 3, 'leverage': 100}])
        self.assertEqual(p['stop_loss'], 49000)
        self.assertEqual([t['price'] for t in p['take_profits']], [45688, 43888])
        self.assertTrue(p['requires_review'])

    def test_single_first_hang_entry_is_not_a_winning_recap(self):
        """仅有头仓的连胜标题仍是挂单计划，支持多空与中文括号。@author wuyc"""
        for side, word in [('short', '空'), ('long', '多')]:
            with self.subTest(side=side):
                p = parse_message(f'BTC 睡觉挂单{word}（17连胜）\n挂47000（头仓）100倍2%保证金')
                self.assertEqual(p['action'], 'open')
                self.assertEqual(p['side'], side)
                self.assertEqual(len(p['legs']), 1)
                self.assertEqual(p['legs'][0]['price'], 47000)

    def approved_staged_short(self):
        """人工明确止盈比例后，在隔离行情中挂出两档模拟订单。@author wuyc"""
        self.market.price = 46000
        self.engine.save_settings(1, {'margin_pct': 3, 'fee_rate': 0})
        signal = self.ingest(self.staged_short_message(), auto=False)
        plan = signal['parsed']
        plan['take_profits'][0]['fraction'] = .7
        plan['take_profits'][1]['fraction'] = 1
        self.engine.execute(1, signal['id'], approved=plan)
        return signal

    def test_two_short_limits_fill_separately_then_share_take_profits(self):
        """分两次触价成交并合并持仓，统一止盈，不重复开单。@author wuyc"""
        signal = self.approved_staged_short()
        orders = sorted(self.objects('order'), key=lambda o: o['price'])
        self.assertEqual([o['price'] for o in orders], [47000, 48388])
        self.assertEqual([o['margin_pct'] for o in orders], [2, 3])
        self.assertTrue(all(o['status'] == 'pending' for o in orders))
        self.assertTrue(all(o['leverage'] == 5 and o['stop_loss'] == 49000 for o in orders))
        self.assertEqual(orders[0]['take_profits'], orders[1]['take_profits'])
        self.market.price = 47000
        self.engine.tick()
        self.assertEqual(sorted(o['status'] for o in self.objects('order')), ['filled', 'pending'])
        first_quantity = self.objects('position')[0]['quantity']
        self.market.price = 48388
        self.engine.tick()
        self.assertTrue(all(o['status'] == 'filled' for o in self.objects('order')))
        self.assertEqual(len(self.objects('position')), 1)
        position = self.objects('position')[0]
        self.assertGreater(position['quantity'], first_quantity)
        self.assertEqual(position['stop_loss'], 49000)
        self.assertEqual(position['take_profits'], orders[0]['take_profits'])
        self.engine.execute(1, signal['id'])
        self.assertEqual(len(self.objects('order')), 2)
        self.market.price = 45688
        self.engine.tick()
        self.assertLess(abs(self.objects('position')[0]['quantity'] - position['quantity'] * .3), .001)
        self.market.price = 43888
        self.engine.tick()
        self.assertEqual(self.objects('position')[0]['status'], 'closed')
        self.assertEqual(self.objects('cycle')[0]['outcome'], 'win')

    def test_two_short_entries_close_together_at_shared_stop(self):
        """两档成交后触发同一止损，按一笔完整亏损交易统计。@author wuyc"""
        self.approved_staged_short()
        for price in (47000, 48388, 49000):
            self.market.price = price
            self.engine.tick()
        self.assertEqual(self.objects('position')[0]['status'], 'closed')
        self.assertEqual(self.objects('cycle')[0]['outcome'], 'loss')
        self.assertEqual(self.engine.state(1)['statistics'][0]['losses'], 1)

    def test_historical_plan_preview_refresh_does_not_change_ledger(self):
        """旧历史记录只刷新展示解析，原记录和禁止补单约束保持有效。@author wuyc"""
        signal = self.ingest(self.staged_short_message(), historical=True)
        with self.engine.store.tx() as db:
            signal['parsed']['version'] = 1
            signal['parsed']['legs'] = signal['parsed']['legs'][-1:]
            original = self.engine.store.put(db, 1, 'signal', signal)
        displayed = self.engine.state(1)['signals'][0]
        self.assertEqual([l['price'] for l in displayed['parsed_preview']['legs']], [47000, 48388])
        self.assertEqual(displayed['status'], 'historical')
        with self.engine.store.tx() as db:
            self.assertEqual(self.engine.store.get(db, 1, signal['id']), original)
        with self.assertRaisesRegex(ValueError, '过期'):
            self.engine.execute(1, signal['id'], approved=displayed['parsed_preview'])
        self.assertEqual(self.objects('order'), [])
        self.assertEqual(self.objects('receipt'), [])

    def test_profit_recap_and_snapshot_are_observation(self):
        self.assertEqual(parse_message('BTC在48000提前布局做空单，目前利润200%，战绩汇报')['action'], 'ignore')
        self.assertEqual(parse_message('当前持仓：BTCUSDT·空', 'aoying')['action'], 'snapshot')

    def test_concurrent_retries_only_open_once(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            list(executor.map(lambda _: self.opening(), range(12)))
        self.assertEqual(len(self.objects('position')), 1)
        self.assertEqual(len(self.objects('order')), 1)

    def test_partial_close_and_final_close_one_net_win(self):
        self.opening()
        self.market.price = 90
        self.ingest('BTC 止盈50%仓位', 'partial')
        self.assertEqual(len(self.objects('cycle')), 0)
        self.assertAlmostEqual(self.objects('position')[0]['quantity'], 5)
        self.market.price = 95
        self.ingest('BTC 全部平仓', 'end')
        cycles = self.objects('cycle')
        self.assertEqual(len(cycles), 1)
        self.assertAlmostEqual(cycles[0]['net_pnl'], 74.0375)
        wallet = self.objects('wallet')[0]
        self.assertAlmostEqual(wallet['cash'], 10000 + cycles[0]['net_pnl'])
        self.assertEqual(self.engine.state(1)['statistics'][0]['closed'], 1)
        self.assertEqual(self.engine.state(1)['statistics'][0]['win_rate'], 100)

    def test_net_fees_turn_flat_price_into_loss(self):
        self.opening()
        self.ingest('BTC 全部平仓', 'end')
        self.assertEqual(self.objects('cycle')[0]['outcome'], 'loss')

    def test_historical_never_opens_or_can_be_approved(self):
        s = self.ingest('BTC 做空\n市价进场100', historical=True)
        self.assertEqual(s['status'], 'historical')
        with self.assertRaises(ValueError):
            self.engine.execute(1, s['id'], approved={'action':'open','symbol':'BTC-USDT-SWAP','side':'short','legs':[{'kind':'market'}]})
        self.assertEqual(self.objects('position'), [])

    def test_stale_message_and_edit_never_duplicate_order(self):
        old = self.ingest('BTC 做空\n市价进场100', 'old', timestamp=time.time()-1000)
        self.assertEqual(old['status'], 'historical')
        original = self.opening()
        changed = self.ingest('BTC 做空\n市价进场101', 'open', edited=True)
        self.assertEqual(changed['status'], 'review')
        self.assertEqual(len(changed['revisions']), 1)
        self.assertEqual(len(self.objects('order')), 1)

    def test_add_without_position_does_not_create_new_position(self):
        self.source = 'channel:1:aoying'
        s = self.ingest('加仓：BTCUSDT 永续·做空\n【原仓位】10 BTC\n【加仓量】2 BTC\n【本次加仓均价】100 USDT')
        self.assertEqual(s['status'], 'review')
        self.assertEqual(self.objects('position'), [])

    def test_source_and_user_positions_are_isolated(self):
        self.opening()
        self.source = 'channel:1:aoying'
        s = self.ingest('平仓：BTCUSDT 永续·做空', 'foreign')
        self.assertEqual(s['status'], 'review')
        self.assertEqual(self.objects('position')[0]['status'], 'open')
        with self.engine.store.tx() as db:
            self.assertIsNone(self.engine.store.get(db, 2, self.objects_id()))
    def objects_id(self):
        return stable_id('signal', 1, 'channel:1:sanma', 'open')

    def test_limits_wait_and_resume_after_store_reopen(self):
        s = self.ingest('BTC 做多\n限价90 5倍2%保证金\n止损85')
        self.assertEqual(self.objects('order')[0]['status'], 'pending')
        reopened = FollowEngine(Store(self.engine.store.path), self.market)
        self.market.price = 89
        reopened.tick()
        self.assertEqual(self.objects('order')[0]['status'], 'filled')
        reopened.tick()
        self.assertEqual(len(self.objects('position')), 1)

    def test_paused_blocks_new_order_but_stop_remains_active(self):
        self.opening()
        self.engine.save_settings(1, {'paused':True})
        self.market.price = 111
        self.engine.tick()
        self.assertEqual(self.objects('position')[0]['status'], 'closed')
        self.assertEqual(self.objects('cycle')[0]['outcome'], 'loss')

    def test_leverage_capped_and_market_deviation_rejected(self):
        self.ingest('BTC 做空\n市价进场100 100倍2%保证金\n止损110')
        self.assertEqual(self.objects('position')[0]['leverage'], 5)
        self.source='channel:1:aoying'
        s=self.ingest('开仓：BTCUSDT 永续·做空\n【本次开仓均价】50 USDT', 'deviation')
        self.assertEqual(s['status'], 'review')
        self.assertEqual(len(self.objects('position')), 1)

    def test_non_finite_plan_and_settings_rejected(self):
        with self.assertRaises(ValueError):
            self.engine.save_settings(1, {'initial_balance':float('nan')})
        with self.assertRaises(ValueError):
            validate_plan({'action':'open','side':'short','symbol':'BTC-USDT-SWAP',
                           'legs':[{'kind':'limit','price':float('inf')}]})
        with self.assertRaises(ValueError):
            validate_plan({'action':'open','side':'short','symbol':'BTC-USDT-SWAP',
                           'legs':[{'kind':'market'}], 'take_profits':[{'price':80,'fraction':None}]})

    def test_statistics_periods_and_net_equity_conservation(self):
        zone=ZoneInfo('Asia/Shanghai')
        with self.engine.store.tx() as db:
            for idx, stamp in enumerate(['2026-11-30T23:59:59','2026-12-01T00:00:01','2026-12-07T10:00:00']):
                self.engine.store.put(db,1,'cycle',{'id':f'period:{idx}','source_id':self.source,'mode':'paper',
                    'closed_at':datetime.fromisoformat(stamp).replace(tzinfo=zone).timestamp(),
                    'outcome':'win' if idx==0 else 'loss','net_pnl':1 if idx==0 else -1,'fees':.1})
        self.assertEqual(len(self.engine.state(1,'day')['statistics']),3)
        self.assertEqual(len(self.engine.state(1,'week')['statistics']),2)
        months=self.engine.state(1,'month')['statistics']
        self.assertEqual(months[0]['closed'],2)
        self.assertEqual(months[0]['win_rate'],0)
        # 亏损必须计入分母，日周月金额汇总保持一致。@author wuyc
        self.assertEqual(months[0]['losses'], 2)
        self.assertEqual(months[0]['loss_pnl'], -2)
        for period in ('day', 'week', 'month'):
            rows = self.engine.state(1, period)['statistics']
            self.assertEqual(sum(row['closed'] for row in rows), 3)
            self.assertEqual(sum(row['losses'] for row in rows), 2)
            self.assertEqual(sum(row['profit_pnl'] for row in rows), 1)
            self.assertEqual(sum(row['loss_pnl'] for row in rows), -2)

    def test_live_disabled_cannot_submit(self):
        with patch.dict(os.environ, {'FOLLOW_ALLOW_LIVE_TRADING':'false'}):
            with self.assertRaises(ValueError):
                self.engine.save_settings(1, {'live_enabled':True,'credential_id':1})


if __name__ == '__main__':
    unittest.main()
