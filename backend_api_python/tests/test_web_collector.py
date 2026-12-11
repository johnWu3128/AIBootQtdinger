"""验证免开发应用采集的隔离、去重、历史保护和模拟资金结果。@author wuyc"""
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.services.follow_trading.engine import FollowEngine
from app.services.follow_trading.store import Store
from app.services.follow_trading.web_collector import WebCollector
from test_follow_trading import QuoteFixture


class WebCollectorTests(unittest.TestCase):
    """临时账本与确定性行情，不访问Telegram或交易所账户。@author wuyc"""

    def setUp(self):
        """建立两个隔离用户和一个已绑定的采集来源。@author wuyc"""
        self.tmp = tempfile.TemporaryDirectory()
        self.market = QuoteFixture()
        self.engine = FollowEngine(Store(Path(self.tmp.name) / 'web.sqlite3'), self.market)
        self.engine.settings(1)
        self.engine.settings(2)
        self.manager = WebCollector(self.engine)
        self.pair = self.manager.pair(1)
        self.source = 'channel:1:sanma'
        self.binding = {'source_id': self.source, 'url': 'https://web.telegram.org/k/#-1234567890',
                        'enabled': True, 'auto_paper': True}
        self.manager.bind(1, self.binding)

    def tearDown(self):
        """释放临时账本。@author wuyc"""
        self.tmp.cleanup()

    def message(self, mid='1', **changes):
        """生成有真实原始时间字段的采集测试消息。@author wuyc"""
        return {'source_id': self.source, 'peer': '-1234567890', 'message_id': mid,
                'timestamp': time.time(), 'text': 'BTC 做空\n市价进场100 5倍2%保证金\n止损110',
                'historical': False, 'edited': False, **changes}

    def objects(self, kind):
        """读取测试用户的账本对象。@author wuyc"""
        with self.engine.store.tx() as db:
            return self.engine.store.list(db, 1, kind)

    def test_token_rotation_revocation_and_no_plaintext_storage(self):
        self.assertEqual(self.manager.authenticate(self.pair['token']), 1)
        self.assertNotIn(self.pair['token'], str(self.manager.status(1)))
        self.assertNotIn(self.pair['token'].encode(), self.engine.store.path.read_bytes())
        self.manager.pair(1)
        with self.assertRaises(ValueError):
            self.manager.authenticate(self.pair['token'])
        current = self.manager.pair(1)
        self.manager.revoke(1)
        with self.assertRaises(ValueError):
            self.manager.authenticate(current['token'])

    def test_binding_requires_owner_and_exact_official_numeric_address(self):
        with self.assertRaises(ValueError):
            self.manager.bind(2, self.binding)
        for url in ['https://web.telegram.org.evil/k/#-123', 'https://web.telegram.org/k/#-123?token=x',
                    'javascript:alert(1)', 'http://web.telegram.org/k/#-123']:
            with self.assertRaises(ValueError):
                self.manager.bind(1, {**self.binding, 'url': url})
        with self.assertRaises(ValueError):
            self.manager.ingest(1, self.message(peer='-999'))
        with self.assertRaises(ValueError):
            self.manager.ingest(2, self.message())

    def test_new_message_and_retry_create_only_one_position_and_receipt(self):
        message = self.message()
        result = self.manager.ingest(1, message)
        again = self.manager.ingest(1, message)
        self.assertEqual(result['id'], again['id'])
        self.assertEqual(result['status'], 'executed')
        self.assertEqual(len(self.objects('position')), 1)
        self.assertEqual(len(self.objects('receipt')), 1)

    def test_first_snapshot_old_messages_and_edits_never_auto_execute(self):
        for mid, changes in [('1', {'historical': True}),
                             ('2', {'timestamp': time.time()-600}), ('3', {'edited': True})]:
            result = self.manager.ingest(1, self.message(mid, **changes))
            self.assertIn(result['status'], ('historical', 'review'))
        self.assertFalse(self.objects('position'))
        self.assertFalse(self.objects('receipt'))

    def test_edit_after_fill_preserves_position_and_requires_review(self):
        self.manager.ingest(1, self.message())
        edited = self.manager.ingest(1, self.message(edited=True, text='BTC 加仓50%'))
        self.assertEqual(edited['status'], 'review')
        self.assertEqual(len(self.objects('position')), 1)
        self.assertEqual(len(self.objects('receipt')), 1)

    def test_enabling_auto_paper_does_not_execute_previously_observed_message(self):
        self.manager.bind(1, {**self.binding, 'auto_paper': False})
        message = self.message()
        self.manager.ingest(1, message)
        self.manager.bind(1, self.binding)
        self.manager.ingest(1, message)
        self.assertFalse(self.objects('receipt'))
        self.manager.ingest(1, self.message('2'))
        self.assertEqual(len(self.objects('receipt')), 1)

    def test_web_source_cannot_be_approved_for_live_trading(self):
        self.manager.bind(1, {**self.binding, 'auto_paper': False})
        result = self.manager.ingest(1, self.message())
        with self.assertRaisesRegex(ValueError, '仅支持模拟'):
            self.engine.execute(1, result['id'], 'live')

    def test_api_and_web_paths_cannot_be_enabled_together(self):
        with self.assertRaisesRegex(ValueError, '网页版'):
            self.engine.save_channel(1, {'id': self.source, 'entity_id': '-1001234567890', 'enabled': True})
        self.manager.bind(1, {**self.binding, 'enabled': False})
        self.engine.save_channel(1, {'id': self.source, 'entity_id': '-1001234567890', 'enabled': True})
        with self.assertRaisesRegex(ValueError, 'API监听'):
            self.manager.bind(1, self.binding)

    def test_loss_from_web_messages_is_in_daily_weekly_monthly_statistics(self):
        self.manager.ingest(1, self.message())
        self.market.price = 105
        self.manager.ingest(1, self.message('2', text='BTC 全部平仓'))
        for period in ('day', 'week', 'month'):
            stats = self.engine.state(1, period)['statistics'][0]
            self.assertEqual(stats['closed'], 1)
            self.assertEqual(stats['losses'], 1)
            self.assertEqual(stats['win_rate'], 0)
            self.assertLess(stats['net_pnl'], 0)

    def test_invalid_timestamp_and_missing_flags_are_rejected(self):
        for changes in [{'timestamp': float('nan')}, {'timestamp': time.time()+60},
                        {'historical': 'false'}, {'edited': None}, {'message_id': '../1'}]:
            with self.assertRaises(ValueError):
                self.manager.ingest(1, self.message(**changes))

    def test_http_collector_token_cannot_access_account_or_modify_bindings(self):
        from flask import Flask
        from app.routes.follow_trading import follow_bp
        application = Flask(__name__)
        application.register_blueprint(follow_bp, url_prefix='/api/follow-trading')
        client = application.test_client()
        headers = {'Authorization': 'Bearer ' + self.pair['token']}
        with patch('app.routes.follow_trading.get_runtime', return_value=SimpleNamespace(engine=self.engine)):
            self.assertEqual(client.get('/api/follow-trading/web-collector/feed', headers=headers).status_code, 200)
            self.assertNotEqual(client.get('/api/follow-trading/web-collector/feed').status_code, 200)
            for path in ['/web-collector', '/state']:
                self.assertEqual(client.get('/api/follow-trading' + path, headers=headers).status_code, 401)
            self.assertEqual(client.post('/api/follow-trading/web-collector/bind', json=self.binding,
                                         headers=headers).status_code, 401)
            response = client.post('/api/follow-trading/web-collector/messages', json=self.message(), headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['data']['status'], 'executed')
            self.assertNotIn('token_hash', response.get_data(as_text=True))
            self.manager.revoke(1)
            self.assertNotEqual(client.get('/api/follow-trading/web-collector/feed', headers=headers).status_code, 200)

    def test_discovered_names_are_scoped_and_do_not_create_bindings(self):
        self.manager.report_dialogs(1, {'items': [{'peer': '-999', 'title': '新增老师'}]})
        info = self.manager.status(1)
        self.assertEqual(info['dialogs'][0]['url'], 'https://web.telegram.org/k/#-999')
        self.assertEqual(len(info['bindings']), 1)
        self.assertFalse(self.manager.status(2)['dialogs'])
        for items in [[{'peer': 'x', 'title': '无效'}], [{'peer': '-999', 'title': 'x'*161}], [None]*101]:
            with self.assertRaises(ValueError):
                self.manager.report_dialogs(1, {'items': items})

    def test_server_and_local_transport_cannot_submit_for_each_other(self):
        self.manager.bind(1, {**self.binding, 'transport': 'server'})
        self.assertFalse(self.manager.feed(1))
        self.assertEqual(len(self.manager.feed(1, 'server')), 1)
        with self.assertRaisesRegex(ValueError, '采集端'):
            self.manager.ingest(1, self.message())
        self.assertEqual(self.manager.ingest(1, self.message(), trusted_server=True)['status'], 'executed')
        self.assertEqual(self.objects('signal')[0]['origin'], 'telegram_web_server')

    def test_transport_switch_does_not_replay_observed_messages(self):
        msg = self.message()
        self.manager.bind(1, {**self.binding, 'auto_paper': False})
        self.manager.ingest(1, msg)
        self.manager.bind(1, {**self.binding, 'transport': 'server'})
        self.manager.ingest(1, msg, trusted_server=True)
        self.assertFalse(self.objects('receipt'))

    def test_server_open_partial_close_loss_and_retry(self):
        self.manager.bind(1, {**self.binding, 'transport': 'server'})
        self.manager.ingest(1, self.message(), trusted_server=True)
        self.market.price = 103
        reduction = self.message('2', text='BTC 平仓50%仓位')
        self.manager.ingest(1, reduction, trusted_server=True)
        self.manager.ingest(1, reduction, trusted_server=True)
        self.assertEqual(len(self.objects('fill')), 1)
        self.assertEqual(len(self.objects('cycle')), 0)
        self.manager.ingest(1, self.message('3', text='BTC 全部平仓'), trusted_server=True)
        self.assertEqual(len(self.objects('cycle')), 1)
        for period in ('day', 'week', 'month'):
            stats = self.engine.state(1, period)['statistics'][0]
            self.assertEqual((stats['closed'], stats['losses'], stats['win_rate']), (1, 1, 0))

    def test_internal_browser_endpoints_require_dedicated_secret(self):
        from flask import Flask
        from app.routes.follow_trading import follow_bp
        app = Flask(__name__)
        app.register_blueprint(follow_bp, url_prefix='/api/follow-trading')
        client = app.test_client()
        token_file = Path(self.tmp.name) / 'bridge-token'
        token_file.write_text('test-private-internal-token', encoding='ascii')
        with patch.dict('os.environ', {'FOLLOW_WEB_BRIDGE_TOKEN_FILE': str(token_file)}), \
                patch('app.routes.follow_trading.get_runtime', return_value=SimpleNamespace(engine=self.engine)):
            path = '/api/follow-trading/web-browser/internal/feed'
            for header in ['', 'Bearer ' + self.pair['token']]:
                self.assertNotEqual(client.post(path, json={'user_id': 1}, headers={'Authorization': header}).status_code, 200)
            headers = {'Authorization': 'Bearer test-private-internal-token'}
            self.assertEqual(client.post(path, json={'user_id': 1}, headers=headers).status_code, 200)
            self.assertEqual(client.post(path, json={'user_id': True}, headers=headers).status_code, 400)
            self.assertEqual(client.post('/api/follow-trading/web-browser', json={'command': 'start'}, headers=headers).status_code, 401)
