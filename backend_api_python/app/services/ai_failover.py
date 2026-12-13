"""Claude主用、官方Codex账号备用及自动恢复探测。@author wuyc"""
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlparse

import requests


def bridge_request(path, payload=None, timeout=5):
    """内部随机令牌只从只读卷读取，不把OAuth凭据交给网站。"""
    base = os.getenv('CODEX_BRIDGE_URL', '').rstrip('/')
    if not base:
        raise ValueError('Codex备用服务尚未部署')
    token = Path(os.getenv('CODEX_BRIDGE_TOKEN_FILE', '/run/codex-bridge/token')).read_text().strip()
    with requests.Session() as session:
        session.trust_env = False
        response = session.request('GET' if payload is None else 'POST', base + path,
                                   json=payload, headers={'Authorization': 'Bearer ' + token}, timeout=timeout)
    if not response.ok:
        # 第三方原始异常和响应不进入日志或浏览器。
        raise ValueError('Codex备用调用失败，请检查登录、额度、网络或并发状态')
    return response.json()


class FailoverRouter:
    """短路故障主通道；连续探测成功才恢复，避免反复切换。"""

    def __init__(self, path=None, clock=time.time):
        self.lock = threading.RLock()
        self.clock = clock
        self.path = Path(path) if path else None
        self.enabled = os.getenv('AI_CODEX_FALLBACK_ENABLED', 'false').lower() == 'true'
        if self.path and self.path.exists():
            try:
                self.enabled = bool(json.loads(self.path.read_text())['enabled'])
            except (ValueError, KeyError, OSError):
                pass
        self.active = 'claude'
        self.interval = max(15, min(3600, int(os.getenv('AI_PRIMARY_PROBE_SECONDS', '60'))))
        self.required = max(1, min(5, int(os.getenv('AI_PRIMARY_RECOVERY_SUCCESSES', '2'))))
        self.successes = 0
        self.last_probe = 0
        self.last_switch = 0
        self.last_primary_success = 0
        self.last_failure = ''
        self.last_codex_error = ''
        self.probing = False
        self.result_context = threading.local()

    def configure(self, enabled):
        """管理员可关闭备用；只保存开关，不存储账号令牌。"""
        if not isinstance(enabled, bool):
            raise ValueError('备用开关必须为布尔值')
        with self.lock:
            self.enabled = enabled
            if not enabled:
                self.active = 'claude'
                self.successes = 0
            if self.path:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                temp = self.path.with_suffix('.tmp')
                temp.write_text(json.dumps({'enabled': enabled}), encoding='utf-8')
                os.chmod(temp, 0o600)
                temp.replace(self.path)
        return self.status()

    def status(self):
        """向页面提供路由状态，不输出请求文本或异常原文。"""
        with self.lock:
            return {'enabled': self.enabled, 'active': self.active,
                    'probe_seconds': self.interval, 'recovery_successes': self.successes,
                    'recovery_required': self.required, 'last_probe': self.last_probe,
                    'last_switch': self.last_switch, 'last_primary_success': self.last_primary_success,
                    'last_failure': self.last_failure, 'last_codex_error': self.last_codex_error}

    def call(self, primary, fallback):
        """仅对不可用错误切换；400/422参数错误直接返回，避免无意义重试。"""
        with self.lock:
            use_codex = self.enabled and self.active == 'codex'
        if not use_codex:
            try:
                result = primary()
                with self.lock:
                    self.last_primary_success = self.clock()
                self.result_context.provider = 'claude'
                return result
            except Exception as exc:
                response = getattr(exc, 'response', None)
                status = response.status_code if response is not None else getattr(exc, 'status_code', None)
                if status in (400, 422):
                    raise
                with self.lock:
                    if not self.enabled:
                        raise
                    self.active = 'codex'
                    self.last_switch = self.clock()
                    self.last_probe = self.clock()
                    self.successes = 0
                    self.last_failure = 'Claude暂不可用（' + type(exc).__name__ + '）'
        try:
            result = fallback()
            with self.lock:
                self.last_codex_error = ''
            self.result_context.provider = 'codex'
            return result
        except Exception:
            with self.lock:
                self.last_codex_error = 'Codex调用未完成，请检查授权、账号额度和网络'
            raise ValueError('Claude暂不可用，Codex备用调用未完成；请检查备用账号授权、额度和网络') from None

    def last_result_provider(self):
        """按请求线程记录实际回答来源，避免恢复探测造成界面误标。"""
        return getattr(self.result_context, 'provider', '')

    def probe(self, primary):
        """备用期间限频探测；使用真实小请求，不影响交易线程。"""
        with self.lock:
            if not self.enabled or self.active != 'codex' or self.probing or self.clock()-self.last_probe < self.interval:
                return False
            self.probing = True
            self.last_probe = self.clock()
        try:
            primary()
            with self.lock:
                self.successes += 1
                self.last_primary_success = self.clock()
                if self.successes >= self.required:
                    self.active = 'claude'
                    self.last_switch = self.clock()
                    self.last_failure = ''
                    self.last_codex_error = ''
            return True
        except Exception:
            with self.lock:
                self.successes = 0
            return False
        finally:
            with self.lock:
                self.probing = False


_router = None
_init_lock = threading.Lock()


def is_primary(service, model=None, provider=None):
    """只为用户指定网关的Claude主模型启用账号备用。"""
    selected = provider or service.provider
    return (selected.value == 'custom' and
            urlparse(service.get_base_url(selected)).hostname == 'superaibot.ccwu.cc' and
            (model or service.get_default_model(selected)) == 'claude-opus-4-8')


def primary_probe():
    """直连主模型检测，绕过备用与模板兜底。"""
    from app.services.llm import LLMService, LLMProvider
    service = LLMService(system=True)
    if not is_primary(service):
        raise ValueError('主模型配置已变化，请核对Claude网关')
    return service._call_openai_compatible([{'role': 'user', 'content': '只回复OK'}],
                                          'claude-opus-4-8', 0, service.get_api_key(LLMProvider.CUSTOM),
                                          service.get_base_url(LLMProvider.CUSTOM), 20, use_json_mode=False)


def get_router():
    """进程共享路由器，探测线程独立于跟单和网页请求。"""
    global _router
    with _init_lock:
        if _router is None:
            _router = FailoverRouter(os.getenv('AI_FAILOVER_STATE_PATH', '/app/data/follow-private/ai-failover.json'))

            def monitor():
                """每秒检查一次到期时间，真实调用仍按设定周期限频。"""
                while True:
                    _router.probe(primary_probe)
                    time.sleep(1)
            threading.Thread(target=monitor, name='AIPrimaryRecovery', daemon=True).start()
        return _router
