"""验证备用切换、限频恢复及授权边界，不消耗真实账号额度。@author wuyc"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests
from app.services.ai_failover import FailoverRouter, bridge_request, is_primary


class FailoverTests(unittest.TestCase):
    """主用故障和恢复采用可控时钟，避免依赖网络抖动。"""

    def setUp(self):
        self.now = 1000
        self.router = FailoverRouter(clock=lambda: self.now)
        self.router.enabled = True
        self.primary = Mock(return_value='claude answer')
        self.fallback = Mock(return_value='codex answer')

    def fail_primary(self):
        """模拟网络不可用，确保实际业务调用只提交一次到备用。"""
        self.primary.side_effect = requests.ConnectionError('private-upstream-value')
        self.assertEqual(self.router.call(self.primary, self.fallback), 'codex answer')

    def test_primary_success_never_calls_codex(self):
        self.assertEqual(self.router.call(self.primary, self.fallback), 'claude answer')
        self.assertEqual(self.router.last_result_provider(), 'claude')
        self.fallback.assert_not_called()

    def test_failure_short_circuits_primary_until_recovered(self):
        self.fail_primary()
        self.assertEqual(self.router.call(self.primary, self.fallback), 'codex answer')
        self.assertEqual(self.primary.call_count, 1)
        self.assertEqual(self.fallback.call_count, 2)
        self.assertEqual(self.router.last_result_provider(), 'codex')
        self.assertNotIn('private-upstream', json.dumps(self.router.status()))

    def test_two_real_successful_probes_restore_primary(self):
        self.fail_primary()
        probe = Mock(return_value='OK')
        self.assertFalse(self.router.probe(probe))
        probe.assert_not_called()
        self.now += 60
        self.assertTrue(self.router.probe(probe))
        self.assertEqual(self.router.active, 'codex')
        self.now += 60
        self.assertTrue(self.router.probe(probe))
        self.assertEqual(self.router.active, 'claude')
        self.primary.side_effect = None
        self.assertEqual(self.router.call(self.primary, self.fallback), 'claude answer')
        self.assertEqual(self.fallback.call_count, 1)

    def test_failed_probe_resets_recovery_count(self):
        self.fail_primary()
        self.now += 60
        self.router.probe(Mock(return_value='OK'))
        self.now += 60
        self.router.probe(Mock(side_effect=TimeoutError()))
        self.assertEqual(self.router.successes, 0)
        self.assertEqual(self.router.active, 'codex')

    def test_disabled_does_not_use_account(self):
        self.router.configure(False)
        with self.assertRaises(requests.ConnectionError):
            self.primary.side_effect = requests.ConnectionError()
            self.router.call(self.primary, self.fallback)
        self.fallback.assert_not_called()

    def test_bad_input_is_not_treated_as_service_outage(self):
        response = requests.Response()
        response.status_code = 400
        self.primary.side_effect = requests.HTTPError(response=response)
        with self.assertRaises(requests.HTTPError):
            self.router.call(self.primary, self.fallback)
        self.fallback.assert_not_called()
        self.assertEqual(self.router.active, 'claude')

    def test_expired_codex_does_not_stop_primary_recovery(self):
        self.fallback.side_effect = RuntimeError('secret-oauth-token')
        with self.assertRaises(ValueError) as result:
            self.fail_primary()
        self.assertNotIn('secret-oauth-token', str(result.exception))
        self.now += 60
        self.router.probe(Mock(return_value='OK'))
        self.now += 60
        self.router.probe(Mock(return_value='OK'))
        self.assertEqual(self.router.active, 'claude')

    def test_admin_switch_persists_without_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'routing.json'
            router = FailoverRouter(path)
            router.configure(True)
            self.assertTrue(FailoverRouter(path).enabled)
            self.assertEqual(json.loads(path.read_text()), {'enabled': True})
            router.configure(False)
            self.assertFalse(FailoverRouter(path).enabled)
            with self.assertRaises(ValueError):
                router.configure('true')

    def test_other_provider_model_or_host_is_not_rerouted(self):
        provider = Mock(value='custom')
        service = Mock(provider=provider)
        service.get_base_url.return_value = 'https://superaibot.ccwu.cc/v1'
        service.get_default_model.return_value = 'claude-opus-4-8'
        self.assertTrue(is_primary(service))
        self.assertFalse(is_primary(service, 'other-model'))
        service.get_base_url.return_value = 'https://other.example/v1'
        self.assertFalse(is_primary(service))

    def test_internal_bridge_never_uses_public_proxy_or_exposes_raw_error(self):
        with tempfile.TemporaryDirectory() as directory:
            token = Path(directory) / 'token'
            token.write_text('fixture-internal-token')
            with patch.dict('os.environ', {'CODEX_BRIDGE_URL': 'http://codex-bridge:8091',
                                          'CODEX_BRIDGE_TOKEN_FILE': str(token)}), patch('requests.Session') as factory:
                session = factory.return_value.__enter__.return_value
                response = session.request.return_value
                response.ok = False
                response.text = 'private-upstream-output'
                with self.assertRaises(ValueError) as result:
                    bridge_request('/infer', {'messages': []})
                self.assertFalse(session.trust_env)
                self.assertNotIn('private-upstream-output', str(result.exception))
                self.assertEqual(session.request.call_args.kwargs['headers']['Authorization'], 'Bearer fixture-internal-token')

    def test_website_llm_entry_uses_codex_only_after_primary_failure(self):
        from app.services.llm import LLMService
        service = LLMService(system=True)
        messages = [{'role': 'user', 'content': 'test'}]
        with patch('app.services.ai_failover.is_primary', return_value=True), \
             patch('app.services.ai_failover.get_router', return_value=self.router), \
             patch.object(service, '_call_llm_api_direct', side_effect=TimeoutError()), \
             patch('app.services.ai_failover.bridge_request', return_value={'answer': '{"ok":true}'}) as bridge:
            self.assertEqual(service.call_llm_api(messages), '{"ok":true}')
            self.assertEqual(bridge.call_args.args[1], {'messages': messages, 'json_mode': True})

    def test_website_other_model_preserves_original_route(self):
        from app.services.llm import LLMService
        service = LLMService(system=True)
        with patch('app.services.ai_failover.is_primary', return_value=False), \
             patch.object(service, '_call_llm_api_direct', return_value='direct') as direct, \
             patch('app.services.ai_failover.bridge_request') as bridge:
            self.assertEqual(service.call_llm_api([{'role':'user','content':'test'}], model='other'), 'direct')
            direct.assert_called_once()
            bridge.assert_not_called()

    def test_website_bad_request_value_error_preserves_status(self):
        error = ValueError('bad parameters')
        error.status_code = 422
        with self.assertRaises(ValueError):
            self.router.call(Mock(side_effect=error), self.fallback)
        self.fallback.assert_not_called()


if __name__ == '__main__':
    unittest.main()
