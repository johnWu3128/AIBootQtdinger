"""公开项目导航配置；个人账本不通过公开接口返回。@author wuyc"""
from urllib.parse import urlsplit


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
