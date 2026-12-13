"""Telegram跟单工作台API；沿用网站登录并逐项隔离当前用户。@author wuyc"""
from functools import wraps
import json
from pathlib import Path
import time
import uuid

from flask import Blueprint, jsonify, request, g, send_from_directory

from app.utils.auth import login_required, admin_required
from app.services.follow_trading.runtime import get_runtime
from app.services.follow_trading.parser import parse_message
from app.services.follow_trading.discovery import project_access, project_required

follow_bp = Blueprint('follow_trading', __name__)
WEB = Path(__file__).resolve().parent.parent / 'static' / 'follow-trading'


def endpoint(fn):
    """返回统一错误，不将密钥、会话或第三方响应原文暴露给浏览器。"""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            data = fn(*args, **kwargs)
            response = jsonify({'code': 1, 'msg': 'success', 'data': data})
            response.headers['Cache-Control'] = 'no-store'
            return response
        except (ValueError, TypeError, KeyError) as exc:
            # 只展示本模块产生的中文校验信息，第三方异常统一隐藏。
            message = str(exc)
            if not any('\u4e00' <= c <= '\u9fff' for c in message) or len(message) > 220:
                message = '参数或执行条件无效，请检查输入、行情及账户设置'
            return jsonify({'code': 0, 'msg': message, 'data': None}), 400
        except Exception:
            return jsonify({'code': 0, 'msg': '操作未完成，请检查服务、代理和账户配置；不会自动重发实盘单', 'data': None}), 503
    return wrapped


def body():
    """限制请求尺寸与对象类型，避免任意大型文本写入账本。"""
    if request.content_length and request.content_length > 65536:
        raise ValueError('请求内容过大')
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError('请求必须是JSON对象')
    return data


def telegram():
    """登录操作只在持有会话的领导worker进行。"""
    manager = get_runtime().telegram
    if not manager:
        raise ValueError('当前worker不是监听进程，请将GUNICORN_WORKERS设为1后重试')
    return manager


def web_collector():
    """使用现有账本构造网页版受限接入服务。@author wuyc"""
    from app.services.follow_trading.web_collector import WebCollector
    return WebCollector(get_runtime().engine)


def collector_user(manager):
    """采集令牌仅在专用端点认证，不授予网站登录权限。@author wuyc"""
    auth = request.headers.get('Authorization', '')
    return manager.authenticate(auth[7:] if auth.startswith('Bearer ') else '')


@follow_bp.route('/web-collector', methods=['GET', 'POST', 'DELETE'])
@login_required
@endpoint
def collector_config():
    """网站本人可查看、配对及撤销采集器。@author wuyc"""
    manager = web_collector()
    if request.method == 'POST':
        body()
        return manager.pair(g.user_id)
    if request.method == 'DELETE':
        return manager.revoke(g.user_id)
    return manager.status(g.user_id)


@follow_bp.route('/web-collector/bind', methods=['POST'])
@login_required
@endpoint
def collector_bind():
    """只有网站本人可修改来源绑定和自动模拟开关。@author wuyc"""
    return web_collector().bind(g.user_id, body())


@follow_bp.route('/web-collector/feed')
@endpoint
def collector_feed():
    """采集器只读自己的已绑定频道配置。@author wuyc"""
    manager = web_collector()
    return manager.feed(collector_user(manager))


@follow_bp.route('/web-collector/messages', methods=['POST'])
@endpoint
def collector_messages():
    """采集器提交原始消息，禁止指定实盘或绕过解析。@author wuyc"""
    manager = web_collector()
    user_id = collector_user(manager)
    return manager.ingest(user_id, body())


@follow_bp.route('/web-collector/dialogs', methods=['POST'])
@endpoint
def collector_dialogs():
    """同步本人网页版已渲染的聊天名称，供界面动态选择。@author wuyc"""
    manager = web_collector()
    return manager.report_dialogs(collector_user(manager), body())


@follow_bp.route('/web-browser', methods=['GET', 'POST'])
@login_required
@endpoint
def browser_session():
    """本人可启动、暂停或清除本站独立浏览器，不能指定其他用户。@author wuyc"""
    from app.services.follow_trading.web_browser import browser_call
    if request.method == 'GET':
        return browser_call(g.user_id)
    data = body()
    command = data.get('command')
    if command not in ('start', 'pause', 'clear', 'password', 'search'):
        raise ValueError('请选择有效的浏览器操作')
    payload = {}
    if command == 'password':
        value = data.get('password')
        if not isinstance(value, str) or not 1 <= len(value) <= 256:
            raise ValueError('请输入Telegram两步验证密码')
        payload['password'] = value
    if command == 'search':
        value = data.get('title')
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 160:
            raise ValueError('请输入要查找的聊天名称')
        payload['title'] = value.strip()
    return browser_call(g.user_id, command, payload)


@follow_bp.route('/web-browser/internal/<operation>', methods=['POST'])
@endpoint
def browser_internal(operation):
    """只接受容器服务令牌，来源归属及交易条件仍由跟单引擎校验。@author wuyc"""
    from app.services.follow_trading.web_browser import verify_bridge
    verify_bridge(request.headers.get('Authorization', ''))
    data = body()
    user_id = data.get('user_id')
    if isinstance(user_id, bool) or not isinstance(user_id, int) or not 1 <= user_id < 10**12:
        raise ValueError('用户编号无效')
    manager = web_collector()
    if operation == 'feed':
        return manager.feed(user_id, 'server')
    if operation == 'dialogs':
        return manager.report_dialogs(user_id, data)
    if operation == 'messages':
        return manager.ingest(user_id, data, trusted_server=True)
    raise ValueError('未知浏览器回调')


@follow_bp.route('/ui/')
def workbench():
    """公开页面外壳，数据接口仍要求网站Bearer登录。"""
    response = send_from_directory(WEB, 'index.html')
    response.headers['Cache-Control'] = 'no-store'
    return response


@follow_bp.route('/assets/<path:name>')
def asset(name):
    """提供工作台资源；不暴露账本目录。"""
    if name not in ('app.js', 'app.css', 'nav.js', 'brand-logo.svg', 'brand-mark.svg',
                    'discover.js', 'discover.css', 'rational.js', 'rational.css', 'rational-data.json',
                    'shell.js', 'shell.css', 'project.js', 'ai-settings.js'):
        return '', 404
    response = send_from_directory(WEB, name)
    response.headers['Cache-Control'] = 'no-cache'
    return response


@follow_bp.route('/discover/')
def discover_page():
    """独立项目导航，沿用澄策品牌及原网站登录。@author wuyc"""
    response = send_from_directory(WEB, 'discover.html')
    response.headers['Cache-Control'] = 'no-store'
    return response


@follow_bp.route('/rational/')
@follow_bp.route('/rational/<section>')
def rational_page(section='home'):
    """理性跟单展示及频道导航，使用本站群入口。@author wuyc"""
    if section not in ('home', 'guide', 'dingtalk'):
        return jsonify({'code': 404, 'msg': '页面不存在'}), 404
    response = send_from_directory(WEB, 'rational.html')
    response.headers['Cache-Control'] = 'no-store'
    return response


@follow_bp.route('/discovery')
@endpoint
def discovery_public():
    """公开返回导航，不包含用户身份、余额或交易。@author wuyc"""
    from app.services.follow_trading.discovery import public_config
    return public_config(get_runtime().engine)


@follow_bp.route('/discovery/admin')
@login_required
@project_required(admin=True)
@endpoint
def discovery_admin():
    """配置编辑中的实际项目地址仅供管理员读取。@author wuyc"""
    from app.services.follow_trading.discovery import config
    return config(get_runtime().engine)


@follow_bp.route('/projects/access')
@login_required
@endpoint
def rational_access():
    """按钮进入前核验本人会员权限，不使用浏览器自报角色。@author wuyc"""
    return project_access()


@follow_bp.route('/rational/project/<project_id>')
def rational_project_page(project_id):
    """公开空壳无项目数据，详情由受会员校验的数据接口加载。@author wuyc"""
    from app.services.follow_trading.discovery import PROJECTS
    if project_id not in PROJECTS:
        return '', 404
    response = send_from_directory(WEB, 'project.html')
    response.headers['Cache-Control'] = 'no-store'
    return response


@follow_bp.route('/projects/<project_id>')
@login_required
@project_required
@endpoint
def rational_project(project_id):
    """普通会员只能获取本地详情，不下发外部地址或邀请码。@author wuyc"""
    from app.services.follow_trading.discovery import PROJECTS
    if project_id not in PROJECTS:
        raise ValueError('项目不存在')
    return {k: v for k, v in PROJECTS[project_id].items() if k not in ('source_url', 'target_url')}


@follow_bp.route('/projects/<project_id>/addresses')
@login_required
@project_required(admin=True)
@endpoint
def rational_project_addresses(project_id):
    """真实地址由服务端单独授权，不写入公共脚本或页面。@author wuyc"""
    from app.services.follow_trading.discovery import PROJECTS
    if project_id not in PROJECTS:
        raise ValueError('项目不存在')
    return {k: PROJECTS[project_id][k] for k in ('source_url', 'target_url')}


@follow_bp.route('/discovery', methods=['POST'])
@login_required
@admin_required
@project_required(admin=True)
@endpoint
def discovery_save():
    """仅站点管理员可修改全站群入口及导航。@author wuyc"""
    from app.services.follow_trading.discovery import config
    return config(get_runtime().engine, body())


@follow_bp.route('/binance-paper', methods=['GET', 'POST'])
@login_required
@endpoint
def binance_paper():
    """本人独立币安模拟；接口不提供实盘执行选项。@author wuyc"""
    manager = get_runtime().binance_paper
    if request.method == 'POST':
        manager.save(g.user_id, body())
    return manager.state(g.user_id, request.args.get('period', 'day'))


@follow_bp.route('/binance-paper/positions/<position_id>/close', methods=['POST'])
@login_required
@endpoint
def binance_paper_close(position_id):
    """按币安当前买卖价平本人模拟持仓。@author wuyc"""
    data = body()
    return get_runtime().binance_paper.engine.close_position(g.user_id, position_id, data.get('fraction', 1))


@follow_bp.route('/binance-paper/quote')
@login_required
@endpoint
def binance_paper_quote():
    """显示实际行情来源与时间，行情不可用时明确失败。@author wuyc"""
    return get_runtime().binance_paper.engine.market.quote(request.args.get('symbol', 'BTC-USDT-SWAP'))


@follow_bp.route('/state')
@login_required
@endpoint
def state():
    """返回当前用户的信号、持仓、订单和统计。"""
    runtime = get_runtime()
    result = runtime.engine.state(g.user_id, request.args.get('period', 'day'), request.args.get('mode', 'paper'))
    result['worker']['leader'] = runtime.leader
    result['telegram'] = telegram().status(g.user_id)
    result['telegram'].pop('qr_url', None)
    result['web_collector'] = web_collector().status(g.user_id)
    import os
    result['live_allowed'] = os.getenv('FOLLOW_ALLOW_LIVE_TRADING', 'false').lower() == 'true'
    # 普通用户只看到自己的模型状态，管理员备用路由不向其他账号暴露。@author wuyc
    from app.services.llm import LLMService
    from app.services.user_ai import AIConfigurationError, load_config
    try:
        service = LLMService()
        config, user = load_config(g.user_id)
        result['ai'] = {'provider': service.provider.value, 'base_url': service.get_base_url(),
                        'model': service.get_default_model(), 'configured': bool(service.get_api_key())}
        if config is None and user['role'] == 'admin':
            from app.services.ai_failover import get_router
            result['ai']['failover'] = get_router().status()
    except AIConfigurationError:
        result['ai'] = {'configured': False, 'model': '', 'provider': '', 'base_url': ''}
    from app.services.follow_trading.replay import ReplayManager
    result['replays'] = ReplayManager(runtime.engine).state(g.user_id)
    return result


@follow_bp.route('/replays', methods=['GET', 'POST'])
@login_required
@endpoint
def historical_replay():
    """本人老师的历史回放入口，独立于实时模拟和实盘账本。@author wuyc"""
    from app.services.follow_trading.replay import ReplayManager
    manager = ReplayManager(get_runtime().engine)
    if request.method == 'POST':
        return manager.start(g.user_id, body())
    source = request.args.get('source_id', '')
    return next((j for j in manager.state(g.user_id, details=True) if j['source_id'] == source), None)


@follow_bp.route('/settings', methods=['POST'])
@login_required
@endpoint
def settings():
    """更新当前用户自己的交易配置。"""
    return get_runtime().engine.save_settings(g.user_id, body())


@follow_bp.route('/channels', methods=['POST'])
@login_required
@endpoint
def channels():
    """绑定频道ID与自动跟随开关。"""
    return get_runtime().engine.save_channel(g.user_id, body())


@follow_bp.route('/preview', methods=['POST'])
@login_required
@endpoint
def preview():
    """粘贴消息只解析预览，不保存、不成交。"""
    data = body()
    if data.get('parser', 'auto') not in ('auto', 'sanma', 'aoying') or not isinstance(data.get('text'), str) or len(data['text']) > 16000:
        raise ValueError('请选择解析器，并输入不超过16000字的消息')
    return parse_message(data['text'], data.get('parser', 'auto'))


@follow_bp.route('/messages', methods=['POST'])
@login_required
@endpoint
def manual_message():
    """手工消息默认只观察，明确勾选模拟后才可进入模拟执行队列。"""
    data = body()
    if data.get('simulate', False) is not True and data.get('simulate', False) is not False:
        raise ValueError('模拟开关必须为布尔值')
    engine = get_runtime().engine
    item = engine.ingest(g.user_id, str(data.get('source_id', '')), 'manual:' + uuid.uuid4().hex,
                         data.get('text'), historical=not data.get('simulate', False),
                         origin='manual', auto=False)
    if data.get('simulate') and item['status'] == 'ready':
        engine.execute(g.user_id, item['id'], 'paper')
    with engine.store.tx() as db:
        return engine.store.get(db, g.user_id, item['id'])


@follow_bp.route('/signals/<signal_id>/approve', methods=['POST'])
@login_required
@endpoint
def approve(signal_id):
    """人工修订明确的结构化参数后执行，不支持历史消息补单。"""
    data = body()
    return get_runtime().engine.execute(g.user_id, signal_id, data.get('mode', 'paper'), data.get('plan'))


@follow_bp.route('/positions/<position_id>/close', methods=['POST'])
@login_required
@endpoint
def close(position_id):
    """按剩余持仓比例平仓。"""
    return get_runtime().engine.close_position(g.user_id, position_id, body().get('fraction', 1))


@follow_bp.route('/orders/<order_id>/cancel', methods=['POST'])
@login_required
@endpoint
def cancel(order_id):
    """只撤销本人本网站挂单，不做交易所账户级全撤。"""
    body()
    runtime = get_runtime()
    with runtime.engine.store.tx() as db:
        order = runtime.engine.store.get(db, g.user_id, order_id)
        if not order or order.get('status') not in ('pending', 'submitted', 'partially_filled'):
            raise ValueError('挂单不存在或已不允许撤销')
        if order['mode'] == 'paper':
            order['status'] = 'cancelled'
            return runtime.engine.store.put(db, g.user_id, 'order', order)
    from app.services.follow_trading.live import client_for, reconcile_order
    client = client_for(g.user_id, order['credential_id'])
    client.cancel_order(market_type='swap', symbol=order['symbol'], cl_ord_id=order['id'])
    reconcile_order(runtime.engine, g.user_id, order['id'], client)
    return {'status': 'cancel_requested'}


@follow_bp.route('/quote')
@login_required
@endpoint
def quote():
    """查询固定OKX主机的受支持合约实价。"""
    import re
    symbol = request.args.get('symbol', 'BTC-USDT-SWAP')
    if not re.fullmatch(r'[A-Z0-9]{2,12}-USDT-SWAP', symbol):
        raise ValueError('请输入有效的USDT永续合约名')
    return get_runtime().engine.market.quote(symbol)


@follow_bp.route('/telegram/config', methods=['POST'])
@login_required
@endpoint
def telegram_config():
    """保存本人的开发应用信息。"""
    data = body()
    return telegram().configure(g.user_id, data.get('api_id'), data.get('api_hash'))


@follow_bp.route('/telegram/qr', methods=['POST'])
@login_required
@endpoint
def telegram_qr():
    """申请扫码登录并生成SVG二维码，不在日志记录扫码令牌。"""
    body()
    manager = telegram()
    result = manager.call(manager.start_qr(g.user_id))
    if result.get('qr_url'):
        import qrcode
        import qrcode.image.svg
        import base64
        import io
        image = qrcode.make(result['qr_url'], image_factory=qrcode.image.svg.SvgPathImage)
        output = io.BytesIO()
        image.save(output)
        result['qr_image'] = 'data:image/svg+xml;base64,' + base64.b64encode(output.getvalue()).decode()
        result.pop('qr_url', None)
    return result


@follow_bp.route('/telegram/status')
@login_required
@endpoint
def telegram_status():
    """轮询扫码进度，不返回原始二维码令牌。"""
    result = telegram().status(g.user_id)
    result.pop('qr_url', None)
    return result


@follow_bp.route('/telegram/password', methods=['POST'])
@login_required
@endpoint
def telegram_password():
    """完成可选两步验证，密码不保存。"""
    value = body().get('password')
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        raise ValueError('请输入有效的两步验证密码')
    manager = telegram()
    return manager.call(manager.password(g.user_id, value))


@follow_bp.route('/telegram/dialogs')
@login_required
@endpoint
def telegram_dialogs():
    """获取本人已加入频道列表供精确绑定。"""
    manager = telegram()
    return manager.call(manager.dialogs(g.user_id))


@follow_bp.route('/telegram/logout', methods=['POST'])
@login_required
@endpoint
def telegram_logout():
    """撤销网站自己的Telegram授权。"""
    body()
    manager = telegram()
    return manager.call(manager.logout(g.user_id))


@follow_bp.route('/ai/test', methods=['POST'])
@login_required
@admin_required
@endpoint
def ai_test():
    """管理员发起真实模型调用，只返回回答和非敏感配置。"""
    body()
    from app.services.llm import LLMService
    service = LLMService()
    from app.services.ai_failover import get_router
    answer = service.call_llm_api([{'role': 'user', 'content': '请只回复：连接成功'}], temperature=0,
                                  use_fallback=False, use_json_mode=False, try_alternative_providers=False)
    return {'answer': answer[:300], 'provider': service.provider.value,
            'base_url': service.base_url, 'model': service.get_default_model(),
            'actual_provider': get_router().last_result_provider(),
            'routing': get_router().status()}


@follow_bp.route('/ai/codex/status')
@login_required
@admin_required
@endpoint
def codex_status():
    """仅管理员查看Codex授权及一次性设备码。@author wuyc"""
    from app.services.ai_failover import bridge_request, get_router
    return {'account': bridge_request('/status'), 'routing': get_router().status()}


@follow_bp.route('/ai/codex/<action>', methods=['POST'])
@login_required
@admin_required
@endpoint
def codex_action(action):
    """管理员登录、退出、开关和备用通道实际调用验证。@author wuyc"""
    from app.services.ai_failover import bridge_request, get_router
    data = body()
    if action in ('login', 'logout'):
        return bridge_request('/' + action, {})
    if action == 'configure':
        return get_router().configure(data.get('enabled'))
    if action == 'test':
        return bridge_request('/infer', {'messages': [{'role': 'user', 'content': '只回复：备用连接成功'}]}, timeout=190)
    raise ValueError('不支持的Codex操作')
