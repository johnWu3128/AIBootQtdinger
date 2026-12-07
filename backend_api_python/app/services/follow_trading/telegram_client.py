"""通过Telegram独立授权读取本人已加入的频道，不导出桌面tdata。@author wuyc"""
import asyncio
import concurrent.futures
import io
import json
import os
import re
import threading
import time
from urllib.parse import urlparse

from app.utils.credential_crypto import encrypt_credential_blob, decrypt_credential_blob


class TelegramManager:
    """在专用异步线程中维护客户端，授权会话加密后写入持久卷。"""

    def __init__(self, engine):
        self.engine, self.store = engine, engine.store
        self.clients, self.pending_qr, self.states = {}, {}, {}
        self.client_locks = {}
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run_loop, daemon=True, name='FollowTelegram')
        self.thread.start()

    def _run_loop(self):
        """Telegram所有连接只在一个事件循环内使用。"""
        asyncio.set_event_loop(self.loop)
        self.loop.create_task(self._poll())
        self.loop.run_forever()

    def call(self, coroutine, timeout=25):
        """将Web请求交给异步循环，不泄露服务商异常中的凭据。"""
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise ValueError('Telegram连接超时，请检查本项目代理后重试') from None

    def configure(self, user_id, api_id, api_hash):
        """只保存用户主动填写的应用凭据，查询接口不返回原值。"""
        if user_id in self.clients or self.status(user_id).get('has_session'):
            raise ValueError('更换开发应用前请先退出本网站Telegram会话')
        if not str(api_id).isdigit() or not 1 <= int(api_id) <= 2147483647 or not re.fullmatch(r'[a-fA-F0-9]{32}', str(api_hash)):
            raise ValueError('API ID应为正整数，API Hash应为32位十六进制字符串')
        with self.store.tx() as db:
            self.store.put(db, user_id, 'telegram_private', {
                'id': f'telegram_private:{user_id}',
                'encrypted': encrypt_credential_blob(json.dumps({'api_id': int(api_id), 'api_hash': api_hash}))})
        return self.status(user_id)

    def _private(self, user_id):
        """解密当前用户专属的应用和授权会话。"""
        with self.store.tx() as db:
            credentials = self.store.get(db, user_id, f'telegram_private:{user_id}')
            session = self.store.get(db, user_id, f'telegram_session:{user_id}')
        if not credentials:
            raise ValueError('请先在接入设置中填写自己的Telegram API ID和API Hash')
        cfg = json.loads(decrypt_credential_blob(credentials['encrypted']))
        cfg['session'] = decrypt_credential_blob(session['encrypted']) if session else ''
        return cfg

    async def _client(self, user_id):
        """串行创建同一账号的客户端，避免扫码与轮询建立两个会话。@author wuyc"""
        async with self.client_locks.setdefault(user_id, asyncio.Lock()):
            return await self._connect_client(user_id)

    async def _connect_client(self, user_id):
        """使用独立StringSession连接，支持Windows和Linux的HTTP/SOCKS代理。"""
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        import socks
        if user_id in self.clients:
            client = self.clients[user_id]
            if not client.is_connected():
                await client.connect()
            return client
        cfg = self._private(user_id)
        proxy_url = os.getenv('TELEGRAM_PROXY_URL') or os.getenv('HTTPS_PROXY') or os.getenv('https_proxy')
        proxy = None
        if proxy_url:
            parsed = urlparse(proxy_url)
            if parsed.scheme not in ('http', 'socks5', 'socks5h') or not parsed.hostname or not parsed.port:
                raise ValueError('TELEGRAM_PROXY_URL只支持http或socks5代理')
            proxy = (socks.HTTP if parsed.scheme == 'http' else socks.SOCKS5,
                     parsed.hostname, parsed.port, True, parsed.username, parsed.password)
        client = TelegramClient(StringSession(cfg['session']), cfg['api_id'], cfg['api_hash'],
                                proxy=proxy, timeout=12, connection_retries=2,
                                device_model='QuantDinger Follow', system_version='Windows/Linux',
                                app_version='1.0', flood_sleep_threshold=0)
        await client.connect()
        self.clients[user_id] = client
        return client

    async def start_qr(self, user_id):
        """返回一次性扫码地址；图片只返回给已登录的该用户。"""
        client = await self._client(user_id)
        if await client.is_user_authorized():
            await self._save_session(user_id, client)
            return self.status(user_id)
        if user_id in self.pending_qr:
            self.pending_qr.pop(user_id).cancel()
        qr = await client.qr_login()
        self.states[user_id] = {'state': 'waiting_qr', 'message': '请在Telegram手机端：设置 → 设备 → 扫描二维码',
                                'qr_url': qr.url, 'expires_at': qr.expires.timestamp()}
        self.pending_qr[user_id] = asyncio.create_task(self._wait_qr(user_id, qr, client))
        return self.status(user_id)

    async def _wait_qr(self, user_id, qr, client):
        """扫码成功后持久化；双重验证单独收集，不记录密码。"""
        try:
            from telethon.errors import SessionPasswordNeededError
            try:
                await qr.wait(timeout=120)
            except SessionPasswordNeededError:
                self.states[user_id] = {'state': 'password_required', 'message': '请输入Telegram两步验证密码'}
                return
            await self._save_session(user_id, client)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            self.states[user_id] = {'state': 'error', 'message': '扫码未完成，请刷新二维码重试',
                                    'error_type': type(exc).__name__}
        finally:
            self.pending_qr.pop(user_id, None)

    async def password(self, user_id, password):
        """仅向Telegram提交两步验证密码，绝不持久化密码。"""
        if self.states.get(user_id, {}).get('state') != 'password_required':
            raise ValueError('当前没有待完成的两步验证')
        client = await self._client(user_id)
        try:
            await client.sign_in(password=password)
            await self._save_session(user_id, client)
        except Exception:
            raise ValueError('两步验证未通过，请核对密码') from None
        return self.status(user_id)

    async def _save_session(self, user_id, client):
        """保存加密授权和脱敏资料，不返回手机号或会话字符串。"""
        me = await client.get_me()
        with self.store.tx() as db:
            self.store.put(db, user_id, 'telegram_session', {
                'id': f'telegram_session:{user_id}', 'encrypted': encrypt_credential_blob(client.session.save())})
        self.states[user_id] = {'state': 'authorized', 'message': 'Telegram已授权',
                                'account': {'id': me.id, 'username': me.username or '',
                                            'display_name': ' '.join(filter(None, [me.first_name, me.last_name]))}}

    def status(self, user_id):
        """返回连接状态和临时二维码，永不返回应用密钥和会话。"""
        with self.store.tx() as db:
            configured = bool(self.store.get(db, user_id, f'telegram_private:{user_id}'))
            has_session = bool(self.store.get(db, user_id, f'telegram_session:{user_id}'))
        return {'configured': configured, 'has_session': has_session,
                **self.states.get(user_id, {'state': 'disconnected' if configured else 'not_configured',
                                           'message': '已保存授权，等待连接' if has_session else '请先配置Telegram开发应用'})}

    async def dialogs(self, user_id):
        """列出本人可见的聊天窗口名称，不搜索或加入陌生会话。@author wuyc"""
        client = await self._client(user_id)
        if not await client.is_user_authorized():
            raise ValueError('请先完成Telegram扫码登录')
        result = []
        async for dialog in client.iter_dialogs(limit=500):
            if not getattr(dialog.entity, 'is_self', False):
                result.append({'id': str(dialog.id), 'title': dialog.title or dialog.name or str(dialog.id),
                               'type': 'group' if dialog.is_group else 'channel' if dialog.is_channel else 'user'})
        return result

    async def logout(self, user_id):
        """撤销本网站会话并停止频道监听，不影响其他Telegram设备。"""
        if user_id in self.pending_qr:
            self.pending_qr.pop(user_id).cancel()
        client = await self._client(user_id)
        if await client.is_user_authorized():
            await client.log_out()
        await client.disconnect()
        self.clients.pop(user_id, None)
        with self.store.tx() as db:
            db.execute('DELETE FROM ft_objects WHERE user_id=? AND id=?', (user_id, f'telegram_session:{user_id}'))
            for channel in self.store.list(db, user_id, 'channel'):
                channel['enabled'] = False
                self.store.put(db, user_id, 'channel', channel)
        self.states[user_id] = {'state': 'disconnected', 'message': '网站会话已退出，所有频道监听已停止'}
        return self.status(user_id)

    async def _poll(self):
        """轮询增量消息与近期编辑；记录游标，断线补取但旧消息只观察。"""
        while True:
            try:
                with self.store.tx() as db:
                    rows = db.execute("SELECT DISTINCT user_id FROM ft_objects WHERE kind='telegram_private'").fetchall()
                for row in rows:
                    user_id = int(row[0])
                    try:
                        client = await self._client(user_id)
                        if not await client.is_user_authorized():
                            continue
                        if self.states.get(user_id, {}).get('state') != 'authorized':
                            await self._save_session(user_id, client)
                        with self.store.tx() as db:
                            channels = self.store.list(db, user_id, 'channel')
                        for channel in channels:
                            if not channel['enabled'] or not channel['entity_id']:
                                continue
                            try:
                                await self._poll_channel(user_id, client, channel)
                            except Exception as exc:
                                with self.store.tx() as db:
                                    latest = self.store.get(db, user_id, channel['id'])
                                    if latest:
                                        latest['last_error'] = '该来源读取失败：' + type(exc).__name__
                                        self.store.put(db, user_id, 'channel', latest)
                    except Exception as exc:
                        self.states[user_id] = {'state': 'error', 'message': 'Telegram连接或读取失败，请检查授权/代理',
                                                'error_type': type(exc).__name__}
            except Exception:
                pass
            await asyncio.sleep(5)

    async def _poll_channel(self, user_id, client, channel):
        """单个聊天失败不阻塞其他来源，游标仅在该聊天处理完成后推进。@author wuyc"""
        entity = await client.get_entity(int(channel['entity_id']))
        if not channel.get('cursor'):
            messages = await client.get_messages(entity, limit=10)
            new_cursor = max([m.id for m in messages] or [0])
        else:
            messages = [m async for m in client.iter_messages(entity, min_id=channel['cursor'], reverse=True, limit=100)]
            recent = await client.get_messages(entity, limit=10)
            seen = {m.id for m in messages}
            messages += [m for m in recent if m.id not in seen and m.edit_date]
            new_cursor = max([channel['cursor']] + [m.id for m in messages])
        for message in sorted(messages, key=lambda m: m.id):
            if message.out and not getattr(entity, 'broadcast', False):
                continue
            text = message.message or ('【图片或媒体消息，无可解析文字，请人工查看】' if message.media else '')
            stamp = message.date.timestamp()
            historical = not channel.get('cursor') or stamp < channel['activated_at']
            await asyncio.to_thread(self.engine.ingest, user_id, channel['id'], message.id, text,
                                    stamp, historical, bool(message.edit_date),
                                    getattr(message, 'reply_to_msg_id', None))
        with self.store.tx() as db:
            latest = self.store.get(db, user_id, channel['id'])
            if latest and latest['entity_id'] == channel['entity_id'] and latest['enabled']:
                latest.update(cursor=new_cursor, last_poll=time.time(), last_error='')
                self.store.put(db, user_id, 'channel', latest)
