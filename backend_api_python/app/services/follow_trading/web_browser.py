"""网站账号与隔离的Telegram浏览器服务通信，不传出登录会话。@author wuyc"""
import hmac
import json
import os
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler


def bridge_token():
    """从只读私有卷读取服务令牌，不使用网址传递。@author wuyc"""
    path = os.getenv('FOLLOW_WEB_BRIDGE_TOKEN_FILE', '/run/telegram-web/token')
    try:
        return Path(path).read_text(encoding='ascii').strip()
    except OSError:
        return ''


def verify_bridge(header):
    """内部回调也必须验证独立令牌，网站JWT和采集令牌均不适用。@author wuyc"""
    token = bridge_token()
    if not token or not hmac.compare_digest(header, 'Bearer ' + token):
        raise ValueError('浏览器服务认证失败')


def browser_call(user_id, command='status', payload=None):
    """用户编号只由已认证的网站会话提供，禁止指定其他人的配置路径。@author wuyc"""
    base = os.getenv('FOLLOW_WEB_BRIDGE_URL', '').rstrip('/')
    if not base:
        return {'state': 'unavailable', 'message': '本站尚未启用网页版浏览器服务，可使用本机采集器'}
    token = bridge_token()
    if not token:
        raise ValueError('浏览器服务尚未准备好，请稍后刷新')

    class NoRedirect(HTTPRedirectHandler):
        """拒绝带服务令牌的重定向。@author wuyc"""
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            """固定服务目标，不转发认证头。@author wuyc"""
            return None

    req = Request(base + '/sessions/' + str(int(user_id)) + '/' + command,
                  data=None if payload is None else json.dumps(payload).encode(),
                  headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=8) as response:
            return json.load(response)
    except Exception:
        raise ValueError('浏览器服务暂不可用，请检查服务状态后重试') from None
