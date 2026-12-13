"""币安独立模拟的隔离、时序、胜负、行情和权限回归。@author wuyc"""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

os.environ.setdefault('SECRET_KEY', 'isolated-binance-tests-secret-only')
os.environ['FOLLOW_WORKER_ENABLED'] = 'false'

from app.services.follow_trading.binance_paper import BinanceMarket, BinancePaper, account_balance
from app.services.follow_trading.engine import FollowEngine
from app.services.follow_trading.store import Store
from app.services.follow_trading.discovery import config, safe_link


class Quotes:
    """测试注入行情，不改变生产价格。@author wuyc"""
    def __init__(self):
        self.price = 100

    def quote(self, symbol):
        return dict(symbol=symbol, last=self.price, bid=self.price, ask=self.price,
                    timestamp=time.time(), quantum=.001, minimum=.001,
                    contract_value=1, lot_size=.001, source='test')


class PaperTests(unittest.TestCase):
    """临时账本测试不触及个人账户和真实交易。@author wuyc"""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.quotes = Quotes()
        self.main = FollowEngine(Store(Path(self.tmp.name) / 'main.sqlite3'), self.quotes)
        self.source = self.main.save_channel(1, {'title': '鎏渊-实盘24小时监控', 'parser': 'aoying'})['id']
        self.manager = BinancePaper(self.main, market=self.quotes)
        self.manager.save(1, {'source_id': self.source, 'enabled': True, 'slippage': 0})

    def tearDown(self):
        self.tmp.cleanup()

    def message(self, text, mid='1', **kwargs):
        return self.main.ingest(1, self.source, mid, text, origin='manual', auto=False, **kwargs)

    def open(self, mid='1'):
        self.message('开仓：BTCUSDT 永续·做多\n【开仓量】10 BTC\n【本次开仓均价】100 USDT', mid)
        self.manager.tick()
        return self.manager.state(1)['positions'][0]

    def test_no_orders_in_main_ledger_and_no_duplicate_in_paper(self):
        self.open()
        for _ in range(3):
            self.manager.tick()
        self.assertEqual(len(self.manager.state(1)['orders']), 1)
        self.assertEqual(self.main.state(1)['orders'], [])
        self.assertFalse(self.manager.engine.settings(1)['live_enabled'])

    def test_old_messages_and_snapshots_never_create_position(self):
        self.message('开仓：BTCUSDT 永续·做多\n【开仓量】10 BTC', timestamp=time.time()-1000)
        self.message('BTCUSDT·多\n【持仓量】10 BTC ·【持仓均价】100 USDT', '2')
        self.manager.tick()
        self.assertEqual(self.manager.state(1)['positions'], [])

    def test_add_cannot_replace_missing_opening(self):
        self.message('加仓：BTCUSDT 永续·做多\n【加仓量】5 BTC\n【原仓位】10 BTC →【现仓位】15 BTC', '2')
        self.manager.tick()
        state = self.manager.state(1)
        self.assertEqual(state['orders'], [])
        self.assertEqual(state['signals'][0]['status'], 'review')

    def test_send_time_order_for_open_and_add(self):
        now = time.time()
        self.message('加仓：BTCUSDT 永续·做多\n【加仓量】5 BTC\n【原仓位】10 BTC →【现仓位】15 BTC', '2', timestamp=now+.01)
        self.message('开仓：BTCUSDT 永续·做多\n【开仓量】10 BTC', '1', timestamp=now)
        self.manager.tick()
        state = self.manager.state(1)
        self.assertEqual(len(state['orders']), 2)
        self.assertEqual(len(state['positions']), 1)
        self.assertAlmostEqual(state['positions'][0]['quantity'], 15)

    def test_reduction_and_close_messages_manage_original_position(self):
        self.open()
        self.message('减仓：BTCUSDT 永续·做多\n【减仓量】5 BTC\n【原仓位】10 BTC →【现仓位】5 BTC', '2')
        self.manager.tick()
        self.assertAlmostEqual(self.manager.state(1)['positions'][0]['quantity'], 5)
        self.message('平仓：BTCUSDT 永续·做多', '3')
        self.manager.tick()
        self.assertEqual(self.manager.state(1)['positions'], [])
        self.assertEqual(self.manager.state(1)['summary']['closed'], 1)

    def test_losses_and_wins_count_and_partial_close_not_counted_twice(self):
        position = self.open()
        self.quotes.price = 101
        self.manager.engine.close_position(1, position['id'], .5)
        self.assertEqual(self.manager.state(1)['summary']['closed'], 0)
        self.manager.engine.close_position(1, position['id'])
        self.quotes.price = 100
        position = self.open('2')
        self.quotes.price = 99
        self.manager.engine.close_position(1, position['id'])
        for period in ('day', 'week', 'month'):
            state = self.manager.state(1, period)
            self.assertEqual(state['summary']['wins'], 1)
            self.assertEqual(state['summary']['losses'], 1)
            self.assertEqual(state['summary']['win_rate'], 50)
            self.assertEqual(state['statistics'][0]['closed'], 2)
            self.assertEqual(state['statistics'][0]['win_rate'], 50)
        self.assertEqual(self.main.state(1)['statistics'], [])

    def test_pause_resume_skips_missed_messages_but_protects_position(self):
        self.open()
        self.manager.save(1, {'enabled': False})
        self.message('开仓：ETHUSDT 永续·做多\n【开仓量】10 ETH', '2')
        self.quotes.price = 90
        self.manager.tick()
        self.assertEqual(self.manager.state(1)['summary']['losses'], 1)
        self.quotes.price = 100
        self.manager.save(1, {'enabled': True})
        self.manager.tick()
        self.assertEqual(self.manager.state(1)['positions'], [])

    def test_account_and_source_isolation_and_immutable_capital(self):
        self.open()
        self.assertEqual(self.manager.state(2)['positions'], [])
        with self.assertRaises(ValueError):
            self.manager.save(2, {'source_id': self.source, 'enabled': True})
        with self.assertRaises(ValueError):
            self.manager.save(1, {'initial_balance': 1e6})
        with self.assertRaises(ValueError):
            self.manager.engine.close_position(2, self.manager.state(1)['positions'][0]['id'])

    def test_persistence_and_edited_message_not_duplicated(self):
        self.open()
        self.message('开仓：BTCUSDT 永续·做多\n【开仓量】11 BTC', '1', edited=True)
        restarted = BinancePaper(self.main, market=self.quotes)
        restarted.tick()
        state = restarted.state(1)
        self.assertEqual(len(state['orders']), 1)
        self.assertEqual(state['signals'][0]['status'], 'review')

    def test_navigation_whitelist_and_no_private_data(self):
        for url in ('javascript:alert(1)', 'https://t.me.evil.test/x', 'https://t.me@evil.test/x', 'http://t.me/x'):
            with self.assertRaises(ValueError):
                safe_link(url, ('t.me',))
        result = config(self.main, {'group_url': 'https://t.me/+test'})
        self.assertEqual(result['group_url'], 'https://t.me/+test')
        self.assertNotIn('wallets', result)
        self.assertNotIn('token', json.dumps(result))


class MarketTests(unittest.TestCase):
    """校验币安报价新鲜度和合约规则。@author wuyc"""
    def market(self, **tick):
        market = BinanceMarket()
        market.cache['instruments'] = (time.time(), {'BTCUSDT': dict(symbol='BTCUSDT', status='TRADING',
            contractType='PERPETUAL', marginAsset='USDT', filters=[
                {'filterType':'LOT_SIZE','stepSize':'.001','minQty':'.001'},
                {'filterType':'MIN_NOTIONAL','notional':'5'}])})
        market.public = lambda *args: {'bidPrice':'100','askPrice':'101','time':time.time()*1000, **tick}
        return market

    def test_min_notional_and_fresh_quote(self):
        quote = self.market().quote('BTC-USDT-SWAP')
        self.assertEqual(quote['source'], 'Binance')
        self.assertAlmostEqual(quote['minimum'], .05)
        self.assertEqual(quote['last'], 100.5)

    def test_stale_crossed_nan_and_unknown_rejected(self):
        for tick in ({'time':(time.time()-21)*1000}, {'bidPrice':'102'}, {'askPrice':'NaN'}, {'time':(time.time()+6)*1000}):
            with self.assertRaises(ValueError):
                self.market(**tick).quote('BTC-USDT-SWAP')
        with self.assertRaises(ValueError):
            self.market().quote('XAU-USDT-SWAP')

    def test_private_account_only_signed_get_no_order_endpoint(self):
        module = SimpleNamespace(_load_credential_config=lambda cid,user_id: {'exchange_id':'binance','api_key':'test','secret_key':'test'})
        values = [SimpleNamespace(status_code=200,json=lambda:{'serverTime':int(time.time()*1000)}),
                  SimpleNamespace(status_code=200,json=lambda:[{'asset':'USDT','balance':'123','availableBalance':'120'}])]
        with patch.dict('sys.modules', {'app.services.exchange_execution': module}), patch('requests.get', side_effect=values) as get:
            result = account_balance(9, 1)
        self.assertEqual(result['available_balance'], 120)
        self.assertEqual(len(get.call_args_list), 2)
        self.assertTrue(get.call_args_list[1].args[0].endswith('/fapi/v3/balance'))
        self.assertIn('signature', get.call_args_list[1].kwargs['params'])
        self.assertNotIn('secret', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
