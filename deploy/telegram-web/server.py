"""独立的官方Telegram Web K浏览器；只在内部网络提供本人扫码和文字采集。@author wuyc"""
import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import sqlite3
import threading
import time
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

HOME = Path(os.getenv('FOLLOW_WEB_HOME', '/telegram-web'))
AUTH = Path(os.getenv('FOLLOW_WEB_BRIDGE_TOKEN_FILE', '/run/telegram-web/token'))
HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
AUTH.parent.mkdir(parents=True, exist_ok=True)
if not AUTH.exists():
    AUTH.write_text(secrets.token_urlsafe(48), encoding='ascii')
    AUTH.chmod(0o640)
TOKEN = AUTH.read_text(encoding='ascii').strip()
EXTRACT = Path(os.getenv('FOLLOW_WEB_EXTRACTOR', str(Path(__file__).with_name('telegram_web_extract.js')))).read_text(encoding='utf-8')
DISCOVER = """() => [...document.querySelectorAll('.peer-title[data-peer-id]')]
  .map(e=>({peer:e.dataset.peerId,title:e.textContent.trim()}))
  .filter(e=>/^-?[1-9][0-9]{0,18}$/.test(e.peer)&&e.title&&e.title.length<=160)
  .filter((e,i,a)=>a.findIndex(x=>x.peer===e.peer)===i).slice(0,100)"""
SESSIONS, LOCK = {}, threading.RLock()
MANIFEST = HOME / 'enabled.json'


def persist():
    """原子保存需要恢复的账号编号，不保存网站密码或Telegram密码。@author wuyc"""
    with LOCK:
        temp = MANIFEST.with_suffix('.tmp')
        temp.write_text(json.dumps([uid for uid, s in SESSIONS.items() if s.enabled]), encoding='ascii')
        temp.replace(MANIFEST)


def backend(uid, operation, payload=None):
    """只回调固定内部网址；拒绝重定向，响应错误不打印正文。@author wuyc"""
    class NoRedirect(HTTPRedirectHandler):
        """禁止转发内部认证令牌。@author wuyc"""
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            """拒绝重定向。@author wuyc"""
            return None
    body = json.dumps({**(payload or {}), 'user_id': uid}, ensure_ascii=False).encode()
    req = Request(os.environ['FOLLOW_WEB_BACKEND'].rstrip('/') + '/api/follow-trading/web-browser/internal/' + operation,
                  data=body, headers={'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json'})
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=12) as response:
        value = json.load(response)
    if value.get('code') != 1:
        raise ValueError('网站暂未接受浏览器回调')
    return value['data']


class Session:
    """一个网站用户拥有独立的浏览器配置、去重账本和执行线程。@author wuyc"""
    def __init__(self, uid):
        """只允许服务端验证过的数字编号构造目录。@author wuyc"""
        self.uid, self.enabled = uid, False
        self.commands = queue.Queue(maxsize=4)
        self.lock = threading.RLock()
        self.info = {'state': 'idle', 'message': '尚未启动本站浏览器', 'last_seen': 0}
        self.thread = None
        self.directory = HOME / ('user-' + str(uid))

    def update(self, **info):
        """状态快照只留在内存，二维码不落盘。@author wuyc"""
        with self.lock:
            self.info = {**self.info, **info, 'updated_at': time.time()}

    def status(self):
        """返回当前用户的安全状态，不包含会话、密码和服务令牌。@author wuyc"""
        with self.lock:
            return dict(self.info)

    def start(self):
        """首次启动或恢复浏览器；服务重启后重新建立消息观察基线。@author wuyc"""
        with self.lock:
            if self.thread and self.thread.is_alive():
                if not self.enabled:
                    raise ValueError('浏览器正在停止，请稍后重试')
                return self.status()
            self.enabled = True
            self.update(state='starting', message='正在打开Telegram官方网页版', qr_image=None)
            self.thread = threading.Thread(target=self.work, name='TelegramWeb-' + str(self.uid), daemon=True)
            self.thread.start()
        persist()
        return self.status()

    def control(self, command, data):
        """只接受固定交互，不提供任意URL、脚本、文件或通用浏览器控制。@author wuyc"""
        if command == 'start':
            return self.start()
        if command in ('pause', 'clear'):
            self.enabled = False
            self.update(state='stopping', message='正在停止采集', qr_image=None)
            persist()
            if self.thread:
                self.thread.join(timeout=3)
            if self.thread and self.thread.is_alive():
                if command == 'clear':
                    raise ValueError('浏览器正在停止，请稍后再清除登录')
                return self.status()
            if command == 'clear':
                # 仅删除该数字用户目录中的专用浏览器配置，保留消息去重账本。@author wuyc
                profile = (self.directory / 'profile').resolve()
                if profile.parent != self.directory.resolve() or profile.name != 'profile':
                    raise ValueError('浏览器目录无效')
                if profile.exists():
                    shutil.rmtree(profile)
                self.update(state='idle', message='已清除本站登录；可在Telegram设备列表撤销此设备', qr_image=None)
            return self.status()
        if not self.enabled or not self.thread or not self.thread.is_alive():
            raise ValueError('请先启动本站浏览器')
        if command == 'password':
            if self.status()['state'] != 'password' or not isinstance(data.get('password'), str) or not 1 <= len(data['password']) <= 256:
                raise ValueError('当前不需要两步验证或密码格式无效')
        elif command == 'search':
            if self.status()['state'] != 'authorized' or not isinstance(data.get('title'), str) or not 1 <= len(data['title']) <= 160:
                raise ValueError('请登录后输入聊天名称')
        else:
            raise ValueError('未知操作')
        try:
            self.commands.put_nowait((command, data))
        except queue.Full:
            raise ValueError('操作处理中，请稍后重试') from None
        return self.status()

    def work(self):
        """读取实际页面文字；新会话、网络恢复和重新绑定的首批均只观察。@author wuyc"""
        context = db = None
        try:
            from playwright.sync_api import sync_playwright
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            db = sqlite3.connect(str(self.directory / 'seen.sqlite3'))
            db.execute('CREATE TABLE IF NOT EXISTS seen(source TEXT,mid TEXT,digest TEXT,PRIMARY KEY(source,mid))')
            with sync_playwright() as pw:
                kwargs = {'headless': os.getenv('FOLLOW_WEB_HEADED', 'false') != 'true',
                          'viewport': {'width': 1000, 'height': 800},
                          'args': ['--disable-background-timer-throttling', '--disable-renderer-backgrounding', '--disable-dev-shm-usage']}
                channel = os.getenv('FOLLOW_WEB_CHANNEL', '')
                if channel:
                    kwargs.update(channel=channel, chromium_sandbox=True)
                context = pw.chromium.launch_persistent_context(str(self.directory / 'profile'), **kwargs)
                login = context.pages[0] if context.pages else context.new_page()
                login.goto('https://web.telegram.org/k/', wait_until='domcontentloaded', timeout=60000)
                pages, baselines, last_dialogs = {}, set(), ''
                started, last_good = time.time(), 0
                while self.enabled:
                    try:
                        # 只接受已验证的官方页面；登录截图在成功后立即从状态移除。@author wuyc
                        if not login.url.startswith('https://web.telegram.org/k/'):
                            raise ValueError('登录页已离开官方地址')
                        chats = login.locator('#column-left .chatlist, #column-left .chatlist-container').first
                        # 搜索面板会隐藏聊天列表；已登录的左侧搜索框仍可见，不能误判为扫码页。@author wuyc
                        search = login.locator('#column-left input.input-search, #column-left input[type="text"]').first
                        authorized = chats.count() > 0 and (chats.is_visible() or (search.count() > 0 and search.is_visible()))
                        password = login.locator('input[type="password"]:visible')
                        if not authorized:
                            baselines.clear()
                            if password.count():
                                self.update(state='password', message='请完成Telegram两步验证', qr_image=None)
                            else:
                                qr = login.locator('canvas.qr-canvas, .qr-container, .qr-canvas, .auth-image').first
                                image = qr.screenshot(timeout=1500) if qr.count() and qr.is_visible() else login.screenshot()
                                self.update(state='waiting_qr', message='手机Telegram → 设置 → 设备 → 连接桌面设备，扫描下方官方页面二维码',
                                            qr_image='data:image/png;base64,' + base64.b64encode(image).decode())
                        else:
                            self.update(state='authorized', message='Telegram网页版已登录；正在采集已绑定频道', qr_image=None)
                        try:
                            command, payload = self.commands.get_nowait()
                        except queue.Empty:
                            command, payload = None, {}
                        if command == 'password' and password.count():
                            password.fill(payload.pop('password'))
                            password.press('Enter')
                            self.update(message='已提交两步验证，请稍候；失败时可重新输入')
                        if command == 'search' and authorized:
                            search.fill(payload['title'])
                            self.update(message='已搜索聊天名称，等待同步结果后可在下方选择')
                        if authorized:
                            bindings = backend(self.uid, 'feed')
                            if time.time() - last_good > 20:
                                baselines.clear()
                            observed = {}
                            for page in context.pages:
                                if page.url.startswith('https://web.telegram.org/k/'):
                                    for dialog in page.evaluate(DISCOVER):
                                        observed[dialog['peer']] = dialog
                            items = list(observed.values())[:100]
                            signature = json.dumps(sorted(items, key=lambda x: x['peer']), ensure_ascii=False)
                            if items and signature != last_dialogs:
                                backend(self.uid, 'dialogs', {'items': items})
                                last_dialogs = signature
                            wanted = {b['source_id'] for b in bindings}
                            for source in list(pages):
                                if source not in wanted:
                                    pages.pop(source)[0].close()
                                    baselines.discard(source)
                            for binding in bindings:
                                source = binding['source_id']
                                signature = (binding['peer'], binding['activated_at'])
                                if source not in pages or pages[source][0].is_closed() or pages[source][1] != signature:
                                    if source in pages and not pages[source][0].is_closed():
                                        pages[source][0].close()
                                    page = context.new_page()
                                    # 回调只允许固定官方数字聊天地址，防止内部接口被用于任意导航。@author wuyc
                                    if not re.fullmatch(r'https://web\.telegram\.org/k/#-?[1-9][0-9]{0,18}', binding['url']):
                                        raise ValueError('无效的官方聊天地址')
                                    page.goto(binding['url'], wait_until='domcontentloaded', timeout=45000)
                                    pages[source] = (page, signature)
                                    baselines.discard(source)
                                page = pages[source][0]
                                messages = [m for m in page.evaluate(EXTRACT) if m['peer'] == binding['peer']]
                                if not messages:
                                    continue
                                first = source not in baselines
                                for message in sorted(messages, key=lambda m: (m['timestamp'], int(m['message_id']))):
                                    digest = hashlib.sha256(message['text'].encode()).hexdigest()
                                    previous = db.execute('SELECT digest FROM seen WHERE source=? AND mid=?', (source, message['message_id'])).fetchone()
                                    if previous and previous[0] == digest:
                                        continue
                                    backend(self.uid, 'messages', {**message, 'source_id': source,
                                        'historical': first or message['timestamp'] < started, 'edited': previous is not None})
                                    db.execute('INSERT OR REPLACE INTO seen VALUES(?,?,?)', (source, message['message_id'], digest))
                                    db.commit()
                                baselines.add(source)
                            last_good = time.time()
                            self.update(last_seen=last_good)
                        login.wait_for_timeout(2500)
                    except Exception:
                        baselines.clear()
                        self.update(state='recovering', message='页面或网站暂不可读，恢复后首批仅观察；不重发交易', qr_image=None)
                        # 交给浏览器事件循环等待，保持后台页面正常接收消息。@author wuyc
                        login.wait_for_timeout(5000)
                context.close()
                context = None
        except Exception as exc:
            self.update(state='error', message='浏览器启动或连接失败：' + type(exc).__name__, qr_image=None)
        finally:
            if db:
                db.close()
            if self.status()['state'] != 'error':
                self.update(state='paused', message='已暂停采集，登录保留；已有交易保护继续', qr_image=None)
            # 暂停是显式控制；进程异常退出时清单仍保留，容器重启会恢复。@author wuyc
            while not self.commands.empty():
                self.commands.get_nowait()


class Handler(BaseHTTPRequestHandler):
    """内部服务API不开放端口到宿主机，无通用浏览器自动化入口。@author wuyc"""
    def log_message(self, *args):
        """不记录私有路径、二维码或密码请求。@author wuyc"""
        pass

    def handle_request(self):
        """验证服务身份、用户编号、动作及请求尺寸。@author wuyc"""
        status, result = 200, {}
        try:
            if not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + TOKEN):
                status, result = 403, {'error': 'unauthorized'}
            else:
                match = re.fullmatch(r'/sessions/([1-9][0-9]{0,11})/(status|start|pause|clear|password|search)', self.path)
                if not match:
                    raise ValueError('无效的会话操作')
                uid, command = int(match[1]), match[2]
                size = int(self.headers.get('Content-Length', 0))
                if size > 4096 or size < 0:
                    raise ValueError('请求内容过大')
                payload = json.loads(self.rfile.read(size)) if size else {}
                if not isinstance(payload, dict) or (command == 'status') != (self.command == 'GET'):
                    raise ValueError('请求类型无效')
                with LOCK:
                    session = SESSIONS.get(uid)
                    if session is None:
                        if command != 'status' and len(SESSIONS) >= int(os.getenv('FOLLOW_WEB_MAX_USERS', '4')):
                            raise ValueError('本站浏览器数量已达上限')
                        session = Session(uid)
                        if command != 'status':
                            SESSIONS[uid] = session
                result = session.status() if command == 'status' else session.control(command, payload)
        except ValueError as exc:
            status, result = 400, {'error': str(exc)}
        except Exception:
            status, result = 503, {'error': 'browser unavailable'}
        raw = json.dumps(result, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = handle_request


if __name__ == '__main__':
    if MANIFEST.exists():
        for uid in json.loads(MANIFEST.read_text(encoding='ascii'))[:int(os.getenv('FOLLOW_WEB_MAX_USERS', '4'))]:
            if isinstance(uid, int) and not isinstance(uid, bool) and 1 <= uid < 10**12:
                SESSIONS[uid] = Session(uid)
                SESSIONS[uid].start()
    def supervise():
        """浏览器异常退出后限频恢复；本人暂停的会话不会自行启动。@author wuyc"""
        while True:
            time.sleep(30)
            with LOCK:
                retry = [s for s in SESSIONS.values() if s.enabled and s.thread and not s.thread.is_alive()]
            for session in retry:
                session.start()
    threading.Thread(target=supervise, name='BrowserSupervisor', daemon=True).start()
    ThreadingHTTPServer((os.getenv('FOLLOW_WEB_BIND', '0.0.0.0'), int(os.getenv('FOLLOW_WEB_PORT', '8092'))), Handler).serve_forever()
