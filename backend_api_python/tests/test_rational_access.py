"""会员准入、数据库即时权限和实际地址保密回归。@author wuyc"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from flask import Flask
from app.routes import follow_trading
from app.services.follow_trading.discovery import PROJECTS


class RationalAccessTests(unittest.TestCase):
    """模拟数据库状态验证真实路由装饰器，不写入生产用户。@author wuyc"""
    def setUp(self):
        self.row = {'role': 'user', 'status': 'active', 'vip_expires_at': None, 'vip_is_lifetime': False}
        app = Flask(__name__)
        app.register_blueprint(follow_trading.follow_bp, url_prefix='/api/follow-trading')
        self.client = app.test_client()
        def verify(token):
            return {'user_id': 9, 'role': 'admin' if token == 'spoof-admin' else 'user'} if token else None
        @contextmanager
        def connection():
            yield SimpleNamespace(cursor=lambda: SimpleNamespace(execute=lambda *a: None,
                fetchone=lambda: self.row, close=lambda: None))
        self.auth = patch('app.utils.auth.verify_token', side_effect=verify)
        self.db = patch('app.utils.db.get_db_connection', side_effect=connection)
        self.auth.start(); self.db.start()
        self.addCleanup(self.auth.stop); self.addCleanup(self.db.stop)

    def get(self, path, token='test'):
        return self.client.get('/api/follow-trading/'+path, headers={'Authorization': 'Bearer '+token})

    def test_no_login_cannot_read_detail_or_addresses(self):
        for path in ('projects/ly', 'projects/ly/addresses', 'projects/access', 'discovery/admin'):
            self.assertEqual(self.client.get('/api/follow-trading/'+path).status_code, 401)

    def test_nonmember_and_expired_member_denied(self):
        for expires in (None, datetime.now(timezone.utc)-timedelta(seconds=1)):
            self.row['vip_expires_at'] = expires
            self.assertEqual(self.get('projects/ly').status_code, 403)
            self.assertFalse(self.get('projects/access').json['data']['allowed'])

    def test_valid_member_all_six_projects_but_no_actual_addresses(self):
        self.row['vip_expires_at'] = (datetime.now(timezone.utc)+timedelta(days=1)).isoformat()
        for key in PROJECTS:
            result = self.get('projects/'+key)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers['Cache-Control'], 'no-store')
            raw = result.get_data(as_text=True)
            self.assertNotIn('https://', raw)
            self.assertNotIn('inviteCode', raw)
            self.assertEqual(self.get('projects/'+key+'/addresses').status_code, 403)
        self.assertEqual(self.get('discovery/admin').status_code, 403)

    def test_lifetime_and_admin_without_membership_allowed(self):
        self.row['vip_is_lifetime'] = True
        self.assertEqual(self.get('projects/ly').status_code, 200)
        self.row.update(role='admin', vip_is_lifetime=False)
        self.assertEqual(self.get('projects/ly').status_code, 200)
        self.assertEqual(self.get('projects/ly/addresses').json['data']['target_url'], PROJECTS['ly']['target_url'])

    def test_spoofed_role_and_request_parameter_cannot_upgrade(self):
        self.assertEqual(self.get('projects/ly?admin=true&member=true', 'spoof-admin').status_code, 403)
        self.row['vip_is_lifetime'] = True
        self.assertEqual(self.get('projects/ly/addresses', 'spoof-admin').status_code, 403)

    def test_revocation_and_disabled_user_take_effect_next_request(self):
        self.row['role'] = 'admin'
        self.assertEqual(self.get('projects/ly/addresses').status_code, 200)
        self.row['role'] = 'user'
        self.assertEqual(self.get('projects/ly/addresses').status_code, 403)
        self.row.update(role='admin', status='disabled')
        self.assertEqual(self.get('projects/ly').status_code, 403)

    def test_database_failure_fails_closed(self):
        with patch('app.utils.db.get_db_connection', side_effect=RuntimeError('private database detail')):
            result = self.get('projects/ly')
        self.assertEqual(result.status_code, 503)
        self.assertNotIn('private database detail', result.get_data(as_text=True))

    def test_static_assets_and_empty_shell_do_not_leak_project_addresses(self):
        root = Path(follow_trading.WEB)
        public = ''.join(p.read_text(encoding='utf-8') for p in root.iterdir() if p.is_file() and p.suffix in ('.html','.js','.json'))
        for entry in PROJECTS.values():
            self.assertNotIn(entry['target_url'], public)
            self.assertNotIn(entry['source_url'], public)
        for name in ('discovery.py', '../services/follow_trading/discovery.py', 'project.html'):
            self.assertEqual(self.get('assets/'+name).status_code, 404)
        shell = self.get('rational/project/ly')
        self.assertEqual(shell.status_code, 200)
        self.assertNotIn('182.71', shell.get_data(as_text=True))

    def test_public_discovery_redacts_while_admin_config_preserved(self):
        original = {'teachers':[{'binance_url':PROJECTS['ly']['target_url'], 'binance_15_url':'private', 'name':'test'}]}
        with patch('app.services.follow_trading.discovery.config', return_value=original), patch.object(follow_trading, 'get_runtime', return_value=SimpleNamespace(engine=None)):
            public = self.get('discovery').json['data']
            self.assertEqual(public['teachers'][0]['binance_url'], '')
            self.assertEqual(original['teachers'][0]['binance_15_url'], 'private')
            self.row['role'] = 'admin'
            self.assertEqual(self.get('discovery/admin').json['data'], original)

    def test_unknown_project_and_external_redirects_rejected(self):
        self.row['role'] = 'admin'
        self.assertEqual(self.get('rational/project/unknown').status_code, 404)
        self.assertEqual(self.get('projects/https:evil').status_code, 400)
        data = json.loads((Path(follow_trading.WEB)/'rational-data.json').read_text(encoding='utf-8'))
        links = [l for t in data['teachers'] for l in t['links']]
        self.assertEqual(len(links), 6)
        self.assertTrue(all(l['url'].startswith('/api/follow-trading/rational/project/') for l in links))


if __name__ == '__main__':
    unittest.main()
