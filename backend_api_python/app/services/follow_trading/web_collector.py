"""官方网页版的受限消息接入；不接触Telegram登录凭据。@author wuyc"""
import hashlib
import hmac
import re
import secrets
import time

from .engine import finite


class WebCollector:
    """用户主动配对，采集令牌只可读取绑定和提交模拟消息。@author wuyc"""

    def __init__(self, engine):
        """复用现有按用户隔离的账本。@author wuyc"""
        self.engine, self.store = engine, engine.store

    def status(self, user_id):
        """返回脱敏状态，令牌摘要也不回显。@author wuyc"""
        with self.store.tx() as db:
            value = self.store.get(db, user_id, f'web_collector:{user_id}') or {}
            bindings = self.store.list(db, user_id, 'web_binding')
            dialogs = self.store.get(db, user_id, f'web_dialogs:{user_id}') or {}
        return {'paired': bool(value.get('token_hash')) and value.get('expires_at', 0) > time.time(),
                'expires_at': value.get('expires_at', 0), 'last_seen': value.get('last_seen', 0),
                'last_message': value.get('last_message', 0), 'bindings': bindings,
                'server_last_seen': value.get('server_last_seen', 0),
                'dialogs': dialogs.get('items', []), 'dialogs_at': dialogs.get('observed_at', 0)}

    def report_dialogs(self, user_id, data):
        """只保存当前页面可见的聊天名称，供本人选择；不会自动绑定。@author wuyc"""
        items = data.get('items')
        if not isinstance(items, list) or len(items) > 100:
            raise ValueError('每次最多同步100个当前页面聊天')
        clean, peers = [], set()
        for item in items:
            if not isinstance(item, dict):
                raise ValueError('聊天格式无效')
            peer, title = str(item.get('peer', '')), item.get('title')
            if not re.fullmatch(r'-?[1-9][0-9]{0,18}', peer) or not isinstance(title, str) or not title.strip() or len(title) > 160:
                raise ValueError('聊天名称或数字标识无效')
            if peer not in peers:
                clean.append({'peer': peer, 'title': title.strip(), 'url': 'https://web.telegram.org/k/#' + peer})
                peers.add(peer)
        with self.store.tx() as db:
            self.store.put(db, user_id, 'web_dialogs', {'id': f'web_dialogs:{user_id}',
                           'items': clean, 'observed_at': time.time()})
        return {'count': len(clean)}

    def pair(self, user_id):
        """轮换30天有效的采集令牌，只在创建响应中显示一次。@author wuyc"""
        token = f'csw_{int(user_id)}_' + secrets.token_urlsafe(32)
        with self.store.tx() as db:
            self.store.put(db, user_id, 'web_collector', {
                'id': f'web_collector:{user_id}',
                'token_hash': hashlib.sha256(token.encode()).hexdigest(),
                'expires_at': time.time() + 30 * 86400, 'last_seen': 0, 'last_message': 0})
        return {'token': token, **self.status(user_id)}

    def revoke(self, user_id):
        """立即使当前令牌失效，已有订单保护继续运行。@author wuyc"""
        with self.store.tx() as db:
            self.store.put(db, user_id, 'web_collector', {
                'id': f'web_collector:{user_id}', 'token_hash': '', 'expires_at': 0})
        return self.status(user_id)

    def authenticate(self, token):
        """恒定时间比对摘要，禁止用采集令牌调用网站账号接口。@author wuyc"""
        match = re.fullmatch(r'csw_([1-9][0-9]{0,11})_[A-Za-z0-9_-]{40,64}', str(token))
        if not match:
            raise ValueError('采集令牌无效或已过期，请在网站重新配对')
        user_id = int(match[1])
        with self.store.tx() as db:
            item = self.store.get(db, user_id, f'web_collector:{user_id}') or {}
        if item.get('expires_at', 0) <= time.time() or not hmac.compare_digest(
                item.get('token_hash', ''), hashlib.sha256(token.encode()).hexdigest()):
            raise ValueError('采集令牌无效或已过期，请在网站重新配对')
        return user_id

    def bind(self, user_id, data):
        """按明确的网页版数字聊天地址绑定；名称仅用于展示。@author wuyc"""
        source_id = str(data.get('source_id', ''))
        match = re.fullmatch(r'https://web\.telegram\.org/k/#(-?[1-9][0-9]{0,18})',
                             str(data.get('url', '')).strip())
        if not match:
            raise ValueError('请复制Telegram Web K中该频道的完整数字地址，如https://web.telegram.org/k/#-1234567890')
        for key in ('enabled', 'auto_paper'):
            if not isinstance(data.get(key), bool):
                raise ValueError('采集及模拟开关必须是布尔值')
        peer = match[1]
        transport = data.get('transport', 'local')
        if transport not in ('local', 'server'):
            raise ValueError('请选择本机采集器或本站服务器浏览器')
        with self.store.tx() as db:
            channel = self.store.get(db, user_id, source_id)
            if not channel or 'parser' not in channel:
                raise ValueError('请先选择本人已添加的消息来源')
            if data['enabled'] and channel.get('enabled'):
                raise ValueError('该来源已启用API监听，请先关闭，避免两条链路重复跟单')
            for other in self.store.list(db, user_id, 'web_binding'):
                if other['source_id'] != source_id and other['peer'] == peer:
                    raise ValueError('这个网页版聊天已绑定其他来源，请修改原绑定')
            oid = f'web_binding:{user_id}:{source_id}'
            previous = self.store.get(db, user_id, oid)
            if previous and previous['peer'] != peer:
                raise ValueError('来源不能更换聊天，请新增来源，保留原来的统计归属')
            preserve_start = previous and previous.get('transport', 'local') == transport and previous.get('enabled') and (
                previous.get('auto_paper') or not data['auto_paper'])
            return self.store.put(db, user_id, 'web_binding', {
                'id': oid, 'source_id': source_id, 'peer': peer, 'url': match[0],
                'enabled': data['enabled'], 'auto_paper': data['auto_paper'], 'transport': transport,
                'activated_at': previous['activated_at'] if preserve_start else time.time()})

    def feed(self, user_id, transport='local'):
        """采集器只能获得已启用来源，不返回账号凭据和交易数据。@author wuyc"""
        with self.store.tx() as db:
            config = self.store.get(db, user_id, f'web_collector:{user_id}') or {'id': f'web_collector:{user_id}'}
            config['last_seen' if transport == 'local' else 'server_last_seen'] = time.time()
            self.store.put(db, user_id, 'web_collector', config)
            bindings = self.store.list(db, user_id, 'web_binding')
            return [{'source_id': b['source_id'], 'peer': b['peer'], 'url': b['url'],
                     'title': (self.store.get(db, user_id, b['source_id']) or {}).get('title', ''),
                     'activated_at': b['activated_at']}
                    for b in bindings if b['enabled'] and b.get('transport', 'local') == transport]

    def ingest(self, user_id, data, trusted_server=False):
        """校验原始时间和聊天归属；首次快照、断线补采与编辑不自动下单。@author wuyc"""
        source_id = str(data.get('source_id', ''))
        mid = str(data.get('message_id', ''))
        if not re.fullmatch(r'[1-9][0-9]{0,19}', mid):
            raise ValueError('缺少有效的原始消息ID')
        stamp = finite(data.get('timestamp'), '原始消息时间', 1, time.time() + 30)
        text = data.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 16000:
            raise ValueError('消息文字不能为空且最多16000字')
        for key in ('historical', 'edited'):
            if not isinstance(data.get(key), bool):
                raise ValueError('必须明确标注首次快照及编辑状态')
        with self.store.tx() as db:
            binding = self.store.get(db, user_id, f'web_binding:{user_id}:{source_id}')
            channel = self.store.get(db, user_id, source_id)
        if not binding or not binding['enabled'] or str(data.get('peer')) != binding['peer']:
            raise ValueError('聊天未启用或与来源绑定不一致')
        if binding.get('transport', 'local') != ('server' if trusted_server else 'local'):
            raise ValueError('采集端与来源绑定不一致，请核对服务器或本机选项')
        if not channel or channel.get('enabled'):
            raise ValueError('来源已启用API监听，请停用网页版采集')
        historical = data['historical'] or stamp < binding['activated_at'] or time.time() - stamp > 20
        item = self.engine.ingest(user_id, source_id, 'web:' + binding['peer'] + ':' + mid,
                                  text, timestamp=stamp,
                                  historical=historical,
                                  edited=data['edited'], origin='telegram_web_server' if trusted_server else 'telegram_web', auto=False)
        fresh = not historical and not data['edited']
        ready = fresh and item['status'] == 'ready'
        for mode, enabled in [('paper', binding['auto_paper']),
                              ('live', trusted_server and channel.get('auto_live'))]:
            if not ready or not enabled:
                continue
            try:
                item = self.engine.execute(user_id, item['id'], mode)
            except Exception:
                with self.store.tx() as db:
                    item = self.store.get(db, user_id, item['id'])
                    item.setdefault('execution_errors', {})[mode] = '执行未完成，请核对行情、风控与执行记录'
                    if item['status'] != 'executed':
                        item.update(status='review', reason='网页版执行未完成，请核对行情、风控与执行记录')
                    else:
                        item['reason'] = '已有执行记录；' + ('实盘' if mode == 'live' else '模拟') + '执行未完成，请核对订单，不会自动重发'
                    item = self.store.put(db, user_id, 'signal', item)
        with self.store.tx() as db:
            config = self.store.get(db, user_id, f'web_collector:{user_id}') or {'id': f'web_collector:{user_id}'}
            config['last_message'] = time.time()
            self.store.put(db, user_id, 'web_collector', config)
        return {'id': item['id'], 'status': item['status'], 'reason': item['reason']}
