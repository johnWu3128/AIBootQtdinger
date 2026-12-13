"""公开项目导航配置；个人账本不通过公开接口返回。@author wuyc"""
from urllib.parse import urlsplit
from datetime import datetime, timezone
from functools import wraps

from flask import g, jsonify


TEACHERS = [
    {'key': 'sanma', 'name': '三马哥VIP频道'},
    {'key': 'liuyuan', 'name': '鎏渊'},
    {'key': 'aoying', 'name': '熬鹰资本'},
    {'key': 'laoemo', 'name': '老恶魔龙头股'},
    {'key': 'xingchen', 'name': 'Btc星辰'},
    {'key': 'alpha', 'name': 'Alpha猎手2026'},
]


def safe_link(value, hosts):
    """导航只接受指定服务的HTTPS链接，防止脚本链接和钓鱼域名。@author wuyc"""
    value = str(value or '').strip()
    if not value:
        return ''
    parsed = urlsplit(value)
    if (len(value) > 1200 or parsed.scheme != 'https' or parsed.hostname not in hosts
            or parsed.username or parsed.password or parsed.port not in (None, 443)):
        raise ValueError('链接必须为对应官方服务的HTTPS地址')
    return value


def config(engine, changes=None):
    """全站管理员维护导航；空链接保持待配置，不套用参考站邀请。@author wuyc"""
    with engine.store.tx() as db:
        item = engine.store.get(db, 0, 'discovery:public') or {
            'id': 'discovery:public', 'group_url': '', 'group_name': '理性跟单',
            'teachers': [{**x, 'telegram_url': '', 'dingtalk_url': '', 'binance_url': '',
                          'binance_15_url': ''} for x in TEACHERS]}
        if changes is not None:
            clean = dict(item)
            if 'group_url' in changes:
                clean['group_url'] = safe_link(changes['group_url'], ('t.me',))
            if 'teachers' in changes:
                if not isinstance(changes['teachers'], list) or len(changes['teachers']) > 30:
                    raise ValueError('老师导航最多30项')
                teachers = []
                for entry in changes['teachers']:
                    name = str(entry.get('name', '')).strip()
                    key = str(entry.get('key', '')).strip()
                    if not name or len(name) > 60 or not key or len(key) > 40:
                        raise ValueError('请填写老师名称和唯一标识')
                    teachers.append({'key': key, 'name': name,
                        'telegram_url': safe_link(entry.get('telegram_url'), ('t.me',)),
                        'dingtalk_url': safe_link(entry.get('dingtalk_url'), ('qr.dingtalk.com',)),
                        'binance_url': safe_link(entry.get('binance_url'), ('www.binance.com', 'binance.com')),
                        'binance_15_url': safe_link(entry.get('binance_15_url'), ('www.binance.com', 'binance.com'))})
                if len({x['key'] for x in teachers}) != len(teachers):
                    raise ValueError('老师唯一标识不能重复')
                clean['teachers'] = teachers
            item = engine.store.put(db, 0, 'discovery', clean)
        return item


def project_access():
    """每次从数据库核对角色和会员有效期，撤销或到期立即生效。@author wuyc"""
    from app.utils.db import get_db_connection
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT role, status, vip_expires_at, vip_is_lifetime FROM qd_users WHERE id = ?', (g.user_id,))
        row = cur.fetchone()
        cur.close()
    if not row or row.get('status') != 'active':
        return {'allowed': False, 'admin': False, 'member': False}
    admin = row.get('role') == 'admin'
    expires = row.get('vip_expires_at')
    if isinstance(expires, str):
        expires = datetime.fromisoformat(expires.replace('Z', '+00:00'))
    if expires and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    member = bool(row.get('vip_is_lifetime') or (expires and expires > datetime.now(timezone.utc)))
    return {'allowed': admin or member, 'admin': admin, 'member': member}


def project_required(fn=None, *, admin=False):
    """项目数据仅管理员或有效会员可读，页面参数不能授予权限。@author wuyc"""
    def decorate(target):
        @wraps(target)
        def checked(*args, **kwargs):
            try:
                access = project_access()
            except Exception:
                return jsonify({'code': 503, 'msg': '暂时无法核验会员权限，请稍后重试', 'data': None}), 503
            if not access['admin' if admin else 'allowed']:
                message = '仅管理员可查看实际项目地址' if admin else '此项目仅有效会员或管理员可进入，请先开通会员'
                return jsonify({'code': 403, 'msg': message, 'data': None}), 403
            return target(*args, **kwargs)
        return checked
    return decorate(fn) if fn else decorate


def public_config(engine):
    """公开导航不返回实际项目地址，配置编辑使用独立管理员接口。@author wuyc"""
    item = config(engine)
    return {**item, 'teachers': [{**x, 'binance_url': '', 'binance_15_url': ''} for x in item['teachers']]}


# 实际外链仅保存在服务端，由管理员专用接口读取。@author wuyc
PROJECTS = {'qv8': {'id': 'qv8', 'name': '老恶魔龙头股', 'multiplier': '1', 'description': '龙头股私域 · 合约 8 年老手', 'returns': ['139.70', '1138.74', '1138.74'], 'data_date': '2026-12-06', 'minimum_reference': 500, 'record_scope': '第三方复制组合历史记录', 'note': '参考站记录组合于2026-11-17开始，历史不足180天。', 'source_url': 'https://win100wu.top/go/qv8', 'target_url': 'https://www.binance.com/zh-CN/copy-trading/lead-details/5317737148348833793?isPrivate=true&inviteCode=ngkvgF2n'}, 'ay1': {'id': 'ay1', 'name': '熬鹰资本', 'multiplier': '1', 'description': '带单 188 天 · 管理资金 605 万 U', 'returns': ['-42.95', '91.43', '296.17'], 'data_date': '2026-12-04', 'minimum_reference': 100, 'record_scope': '第三方复制组合历史记录', 'note': '参考站标注原组合满额，提供1倍和1.5倍项目入口。', 'source_url': 'https://win100wu.top/go/ay1', 'target_url': 'https://www.binance.com/zh-CN/copy-trading/lead-details/5077251255609483777?isPrivate=true&inviteCode=WsbadTNU'}, 'ay15': {'id': 'ay15', 'name': '熬鹰资本', 'multiplier': '1.5', 'description': '带单 188 天 · 管理资金 605 万 U', 'returns': ['-52.58', '-25.56', None], 'data_date': '2026-12-04', 'minimum_reference': 100, 'record_scope': '第三方复制组合历史记录', 'note': '参考站标注原组合满额，提供1倍和1.5倍项目入口。', 'source_url': 'https://win100wu.top/go/ay15', 'target_url': 'https://www.binance.com/zh-CN/copy-trading/lead-details/5307820475574832641'}, 'ly': {'id': 'ly', 'name': '鎏渊', 'multiplier': '1', 'description': '带单 165 天 · 近180天 +66,423%', 'returns': ['69.25', '182.71', '307.25'], 'data_date': '2026-12-04', 'minimum_reference': 100, 'record_scope': '第三方复制组合历史记录', 'note': '参考站标注原组合满额，外链为复制项目；须自行核对其身份。', 'source_url': 'https://win100wu.top/go/ly', 'target_url': 'https://www.binance.com/zh-CN/copy-trading/lead-details/5209834419922420480?isPrivate=true&inviteCode=Vx6zNTlM'}, 'xc': {'id': 'xc', 'name': 'Btc星辰', 'multiplier': '1', 'description': '带单 411 天 · 定比跟单', 'returns': ['32.93', '130.30', '217.04'], 'data_date': '2026-12-06', 'minimum_reference': 100, 'record_scope': '原版带单员历史记录', 'note': '参考站标注原组合满额，使用复制项目入口。', 'source_url': 'https://win100wu.top/go/xc', 'target_url': 'https://www.binance.com/zh-CN/copy-trading/lead-details/5338005664463100673'}, 'ah': {'id': 'ah', 'name': 'Alpha猎手2026', 'multiplier': '1', 'description': '小资金账户 · 近30天 +308%', 'returns': ['56.54', '308.77', '1966.18'], 'data_date': '2026-12-09', 'minimum_reference': 10, 'record_scope': '原版带单员历史记录', 'note': '参考站标注原组合满额，外链为第三方复制项目。', 'source_url': 'https://win100wu.top/go/ah', 'target_url': 'https://www.binance.com/zh-CN/copy-trading/lead-details/5349617639448596225'}}
