"""个人AI隔离、加密、并发和真实配置接口回归。@author wuyc"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import importlib.util
import os
import threading
import unittest
from unittest.mock import patch, Mock

from flask import Flask, g
from app.services import user_ai
from app.services.llm import LLMService, LLMProvider
from app.routes.settings import settings_bp


class UserAITests(unittest.TestCase):
    """数据库替身按真实SQL参数隔离，不访问生产密钥或模型。@author wuyc"""
    def setUp(self):
        self.rows = {}
        self.users = {1: {'id': 1, 'username': 'admin', 'role': 'admin', 'status': 'active'},
                      2: {'id': 2, 'username': 'alice', 'role': 'user', 'status': 'active'},
                      3: {'id': 3, 'username': 'bob', 'role': 'user', 'status': 'active'}}
        outer = self
        class Cursor:
            def execute(self, sql, args=()):
                self.result = None
                if 'FROM qd_users' in sql:
                    self.result = (next((u for u in outer.users.values() if u['username'] == args[0]), None)
                                   if 'username=%s' in sql else outer.users.get(args[0]))
                elif 'SELECT encrypted_config' in sql:
                    self.result = {'encrypted_config': outer.rows[args[0]]} if args[0] in outer.rows else None
                elif 'INSERT INTO qd_user_ai_config' in sql:
                    if 'DO NOTHING' not in sql or args[0] not in outer.rows:
                        outer.rows[args[0]] = args[1]
            def fetchone(self): return self.result
            def close(self): pass
        @contextmanager
        def connect():
            class DB:
                def cursor(self): return Cursor()
                def commit(self): pass
            yield DB()
        self.db = patch('app.services.user_ai.get_db_connection', side_effect=connect)
        self.db.start(); self.addCleanup(self.db.stop)
        self.env = patch.dict(os.environ, {'SECRET_KEY': 'isolated-personal-ai-unit-key'})
        self.env.start(); self.addCleanup(self.env.stop)
        self.app = Flask(__name__)
        self.app.register_blueprint(settings_bp, url_prefix='/api/settings')
        self.auth = patch('app.utils.auth.verify_token', side_effect=lambda token: {'user_id': int(token), 'role': 'admin'})
        self.auth.start(); self.addCleanup(self.auth.stop)
        self.client = self.app.test_client()

    def config(self, model='alice-model', key='private-alice'):
        return {'provider': 'custom', 'base_url': 'https://fixture.invalid/v1', 'model': model, 'api_key': key}

    @unittest.skipUnless(importlib.util.find_spec('pandas'), '完整指标依赖在发布镜像内验证')
    def test_indicator_stream_without_config_never_bills(self):
        """消费真实SSE生成器时已无请求上下文，未配置不得扣费。@author wuyc"""
        from app.routes.indicator import ai_generate
        with patch('app.services.billing_service.get_billing_service') as billing:
            with self.app.test_request_context('/', method='POST', json={'prompt': '生成均线'}):
                g.user_id = 2
                response = ai_generate.__wrapped__()
            text = ''.join(response.response)
            self.assertIn('"error"', text)
            self.assertIn('[DONE]', text)
            billing.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec('pandas'), '完整指标依赖在发布镜像内验证')
    def test_indicator_stream_and_repair_keep_owner_after_request(self):
        """真实生成及修复均使用原请求用户的模型。@author wuyc"""
        from app.routes.indicator import ai_generate
        user_ai.save_config(2, self.config())
        billing = Mock()
        billing.check_and_consume.return_value = (True, '')
        validations = [{'success': False, 'hints': []}, {'success': True, 'hints': []}]
        with patch('app.services.billing_service.get_billing_service', return_value=billing), \
             patch('app.routes.indicator._validate_indicator_code_internal', side_effect=validations), \
             patch.object(LLMService, '_call_openai_compatible', side_effect=['first_code', 'repaired_code']) as transport:
            with self.app.test_request_context('/', method='POST', json={'prompt': '生成均线'}):
                g.user_id = 2
                response = ai_generate.__wrapped__()
            text = ''.join(response.response)
            self.assertIn('repaired_code', text)
            self.assertEqual(transport.call_count, 2)
            for call in transport.call_args_list:
                self.assertEqual(call.args[1], 'alice-model')
                self.assertEqual(call.args[3], 'private-alice')
            self.assertEqual(billing.check_and_consume.call_args.kwargs['user_id'], 2)

    def test_seed_jason_preserves_model_and_never_overwrites(self):
        self.users[2]['username'] = 'jason3120'
        with patch.object(LLMService, 'get_default_model', return_value='existing-model'), \
             patch.object(LLMService, 'get_code_generation_model', return_value='existing-code'), \
             patch.object(LLMService, 'get_base_url', return_value='https://fixture.invalid/v1'), \
             patch.object(LLMService, 'get_api_key', return_value='existing-private-key'):
            user_ai.seed_existing_model('jason3120')
            config, _ = user_ai.load_config(2)
            self.assertEqual(config['model'], 'existing-model')
            self.assertEqual(config['api_key'], 'existing-private-key')
            user_ai.save_config(2, self.config('changed-model'))
            user_ai.seed_existing_model('jason3120')
            self.assertEqual(user_ai.load_config(2)[0]['model'], 'changed-model')
            self.assertNotIn(3, self.rows)

    def test_decorator_normalizes_persisted_owner(self):
        @user_ai.owned_ai
        def task(user_id=None):
            return user_id, user_ai.current_owner()
        with self.app.test_request_context('/'):
            g.user_id = 2
            self.assertEqual(task(user_id=1), (2, 2))
        self.assertIsNone(user_ai.current_owner())

    def test_no_config_never_reads_admin_credentials(self):
        with user_ai.ai_owner(2), patch.object(LLMService, '_call_openai_compatible') as call:
            with self.assertRaises(user_ai.AIConfigurationError):
                LLMService().call_llm_api([])
            call.assert_not_called()

    def test_config_encrypted_and_api_never_returns_key(self):
        result = self.client.put('/api/settings/my-ai', headers={'Authorization': 'Bearer 2'}, json=self.config())
        self.assertEqual(result.status_code, 200)
        self.assertNotIn('private-alice', result.get_data(as_text=True))
        self.assertNotIn('private-alice', self.rows[2])
        read = self.client.get('/api/settings/my-ai', headers={'Authorization': 'Bearer 2'})
        self.assertTrue(read.json['data']['has_api_key'])
        self.assertEqual(read.headers['Cache-Control'], 'no-store')

    def test_other_user_does_not_inherit_and_body_user_id_ignored(self):
        self.client.put('/api/settings/my-ai', headers={'Authorization': 'Bearer 2'}, json={**self.config(), 'user_id': 3})
        response = self.client.get('/api/settings/my-ai', headers={'Authorization': 'Bearer 3'})
        self.assertFalse(response.json['data']['configured'])
        self.assertNotIn(3, self.rows)

    def test_saved_personal_model_overrides_browser_provider_and_codex(self):
        user_ai.save_config(2, self.config())
        with user_ai.ai_owner(2), patch.object(LLMService, '_call_openai_compatible', return_value='OK') as call, \
             patch('app.services.ai_failover.bridge_request') as bridge:
            result = LLMService(provider='openai').call_llm_api([], model='admin-model', provider=LLMProvider.OPENAI)
            self.assertEqual(result, 'OK')
            self.assertEqual(call.call_args.args[1], 'alice-model')
            self.assertEqual(call.call_args.args[3], 'private-alice')
            bridge.assert_not_called()

    def test_personal_failure_no_fallback_or_sensitive_error(self):
        user_ai.save_config(2, self.config())
        with user_ai.ai_owner(2), patch.object(LLMService, '_call_openai_compatible', side_effect=RuntimeError('private-alice')), \
             patch('app.services.ai_failover.bridge_request') as bridge:
            with self.assertRaises(user_ai.AIConfigurationError) as error:
                LLMService().safe_call_llm('s','u',{})
            self.assertNotIn('private-alice', str(error.exception))
            bridge.assert_not_called()

    def test_blank_key_preserved_explicit_clear(self):
        user_ai.save_config(2, self.config())
        config = user_ai.save_config(2, self.config(key=''))
        self.assertEqual(config['api_key'], 'private-alice')
        config = user_ai.save_config(2, {**self.config(key=''), 'clear_api_key': True})
        self.assertEqual(config['api_key'], '')

    def test_no_owner_and_disabled_user_fail_closed(self):
        with self.assertRaises(user_ai.AIConfigurationError): LLMService().get_api_key()
        self.users[2]['status'] = 'disabled'
        with user_ai.ai_owner(2), self.assertRaises(user_ai.AIConfigurationError): LLMService().get_default_model()

    def test_admin_legacy_only_admin(self):
        with user_ai.ai_owner(1): self.assertIsNone(LLMService()._personal_config())
        with user_ai.ai_owner(2), self.assertRaises(user_ai.AIConfigurationError): LLMService()._personal_config()

    def test_shared_service_concurrent_users_and_context_reset(self):
        user_ai.save_config(2, self.config())
        user_ai.save_config(3, self.config('bob-model', 'private-bob'))
        service = LLMService()
        barrier = threading.Barrier(2)
        @user_ai.owned_ai
        def work(user_id):
            barrier.wait()
            return service.get_default_model(), service.get_api_key()
        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(work,2); b = pool.submit(work,3)
            self.assertEqual(a.result(), ('alice-model','private-alice'))
            self.assertEqual(b.result(), ('bob-model','private-bob'))
        self.assertIsNone(user_ai.current_owner())

    def test_authenticated_request_beats_explicit_owner(self):
        user_ai.save_config(2, self.config())
        with self.app.test_request_context('/'):
            g.user_id = 2
            self.assertEqual(LLMService(user_id=1).get_default_model(), 'alice-model')

    def test_unauthenticated_and_validation(self):
        self.assertEqual(self.client.get('/api/settings/my-ai').status_code,401)
        self.assertEqual(self.client.post('/api/settings/my-ai/test').status_code,401)
        for invalid in ({**self.config(), 'base_url':'https://user:secret@fixture.invalid'},
                        {**self.config(), 'provider':'unknown'}, {**self.config(), 'api_key':'key\r\nx:y'}):
            self.assertEqual(self.client.put('/api/settings/my-ai', headers={'Authorization':'Bearer 2'}, json=invalid).status_code,409)

    def test_test_connection_reads_saved_configuration_only(self):
        user_ai.save_config(2,self.config())
        with patch.object(LLMService,'_call_openai_compatible',return_value='OK') as call:
            result=self.client.post('/api/settings/my-ai/test',headers={'Authorization':'Bearer 2'},json={'user_id':1,'api_key':'injected'})
            self.assertEqual(result.status_code,200)
            self.assertEqual(call.call_args.args[3],'private-alice')


if __name__ == '__main__':
    unittest.main()
