"""独立Chrome中的Telegram官方网页版采集器，Windows/Linux共用。@author wuyc"""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time
from urllib.parse import urlparse
import urllib.error
import urllib.request


ROOT = Path(__file__).resolve().parent.parent
PRIVATE = ROOT / 'output' / 'telegram-web'
EXTRACTOR = Path(__file__).with_name('telegram_web_extract.js').read_text(encoding='utf-8')
DISCOVER = """() => {
  const items = new Map();
  for (const el of document.querySelectorAll('.peer-title[data-peer-id]')) {
    const peer = el.dataset.peerId, title = el.textContent.trim();
    if (/^-?[1-9][0-9]{0,18}$/.test(peer) && title && title.length <= 160) items.set(peer, {peer, title});
    if (items.size >= 100) break;
  }
  return [...items.values()];
}"""


def call_api(config, path, payload=None):
    """令牌仅放在请求头；拒绝重定向，避免转发到其他站点。@author wuyc"""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        """不跟随可能泄露令牌的站点重定向。@author wuyc"""
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            """重定向由调用方视为错误处理。@author wuyc"""
            return None
    request = urllib.request.Request(config['server'].rstrip('/') + '/api/follow-trading' + path,
        data=None if payload is None else json.dumps(payload, ensure_ascii=False).encode(),
        headers={'Authorization': 'Bearer ' + config['token'], 'Content-Type': 'application/json'})
    # 本机站点与SSH隧道不经过Windows系统代理。@author wuyc
    handlers = [NoRedirect()]
    if urlparse(config['server']).hostname in ('127.0.0.1', 'localhost', '::1'):
        handlers.append(urllib.request.ProxyHandler({}))
    with urllib.request.build_opener(*handlers).open(request, timeout=20) as response:
        result = json.load(response)
    if result.get('code') != 1:
        raise ValueError('网站未接受采集请求，请检查配对和来源开关')
    return result['data']


def load_config(path, allow_http=False, server=None):
    """只允许网站根地址，远端建议HTTPS或本机SSH隧道。@author wuyc"""
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    if server:
        config['server'] = server
    address = urlparse(config.get('server', ''))
    if address.scheme not in ('http', 'https') or not address.hostname or address.username or address.password \
            or address.query or address.fragment or address.path not in ('', '/'):
        raise ValueError('配置中的server必须是网站根地址')
    if address.scheme == 'http' and address.hostname not in ('127.0.0.1', 'localhost', '::1') and not allow_http:
        raise ValueError('远端HTTP请先使用SSH本机隧道；明确接受明文传输时可加--allow-http')
    if not isinstance(config.get('token'), str) or not config['token'].startswith('csw_'):
        raise ValueError('请在网站Telegram接入页生成并下载采集配置')
    return config


def run(args):
    """每个来源独立页面；首次可见消息只观察，重试保留原始消息时间。@author wuyc"""
    from playwright.sync_api import sync_playwright, Error as BrowserError
    PRIVATE.mkdir(parents=True, exist_ok=True)
    try:
        PRIVATE.chmod(0o700)
    except OSError:
        pass
    config = None if args.login else load_config(args.config, args.allow_http, args.server)
    db = sqlite3.connect(str(PRIVATE / 'collector.sqlite3'))
    db.execute('CREATE TABLE IF NOT EXISTS seen (source TEXT, mid TEXT, digest TEXT, PRIMARY KEY(source,mid))')
    pages, baselines, last_dialogs = {}, set(), ''
    started_at = time.time()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch_persistent_context(str(PRIVATE / 'chrome-profile'),
            channel=args.browser, headless=False, chromium_sandbox=True, viewport={'width': 1280, 'height': 900},
            args=['--disable-background-timer-throttling', '--disable-renderer-backgrounding'])
        login = browser.pages[0] if browser.pages else browser.new_page()
        login.goto('https://web.telegram.org/k/', wait_until='domcontentloaded', timeout=60000)
        print('已打开Telegram官方网页版。请本人扫码；无需申请开发应用，也无需Playwright扩展。', flush=True)
        if args.login:
            print('登录后可以打开需要监控的频道，复制地址栏中的完整数字地址；关闭此专用浏览器结束。', flush=True)
            while browser.pages:
                try:
                    browser.pages[0].wait_for_timeout(1000)
                except BrowserError:
                    break
            return
        while browser.pages:
            try:
                bindings = call_api(config, '/web-collector/feed')
                observed = {}
                for current_page in browser.pages:
                    if current_page.url.startswith('https://web.telegram.org/k/'):
                        for dialog in current_page.evaluate(DISCOVER):
                            observed[dialog['peer']] = dialog
                items = list(observed.values())[:100]
                signature = json.dumps(sorted(items, key=lambda item: item['peer']), ensure_ascii=False)
                if items and signature != last_dialogs:
                    call_api(config, '/web-collector/dialogs', {'items': items})
                    last_dialogs = signature
                wanted = {b['source_id'] for b in bindings}
                for source in list(pages):
                    if source not in wanted:
                        pages.pop(source).close()
                        baselines.discard(source)
                for binding in bindings:
                    source = binding['source_id']
                    if source not in pages or pages[source].is_closed():
                        pages[source] = browser.new_page()
                        pages[source].goto(binding['url'], wait_until='domcontentloaded', timeout=60000)
                        baselines.discard(source)
                    page = pages[source]
                    messages = page.evaluate(EXTRACTOR)
                    messages = [m for m in messages if m['peer'] == binding['peer']]
                    if not messages:
                        continue
                    first = source not in baselines
                    local_source = config['server'].rstrip('/') + '|' + source
                    for message in sorted(messages, key=lambda m: (m['timestamp'], int(m['message_id']))):
                        digest = hashlib.sha256(message['text'].encode()).hexdigest()
                        previous = db.execute('SELECT digest FROM seen WHERE source=? AND mid=?',
                                              (local_source, message['message_id'])).fetchone()
                        if previous and previous[0] == digest:
                            continue
                        result = call_api(config, '/web-collector/messages', {
                            **message, 'source_id': source,
                            'historical': first or message['timestamp'] < started_at,
                            'edited': previous is not None})
                        db.execute('INSERT OR REPLACE INTO seen VALUES (?,?,?)',
                                   (local_source, message['message_id'], digest))
                        db.commit()
                        print(f"已接收一条消息，状态：{result['status']}（不输出正文和令牌）", flush=True)
                    baselines.add(source)
                browser.pages[0].wait_for_timeout(max(3, args.interval) * 1000)
            except (urllib.error.URLError, ValueError):
                # 网络恢复后的首批消息降级观察，避免把断线期间的策略当成新指令。@author wuyc
                baselines.clear()
                print('网站暂未连接，请检查地址、配对令牌和网络；恢复首批只观察。', flush=True)
                time.sleep(10)
            except BrowserError:
                baselines.clear()
                print('浏览器页面暂不可读，请检查是否仍登录、频道是否打开；不猜测消息。', flush=True)
                if not browser.pages:
                    break
                time.sleep(5)
    db.close()


def main():
    """提供只登录和持续采集两种入口，默认私有文件不进入Git。@author wuyc"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--login', action='store_true', help='仅打开官方网页版供本人扫码')
    parser.add_argument('--config', type=Path, default=PRIVATE / 'collector.private.json')
    parser.add_argument('--browser', choices=('chrome', 'msedge'), default='chrome')
    parser.add_argument('--interval', type=int, default=5)
    parser.add_argument('--allow-http', action='store_true')
    parser.add_argument('--server', help='覆盖网站地址，例如通过SSH隧道访问的http://127.0.0.1:18888')
    args = parser.parse_args()
    try:
        run(args)
    except KeyboardInterrupt:
        print('采集已停止；服务器已有模拟仓位的保护仍继续。')
    except Exception as error:
        # 原始异常可能包含请求头、私人路径或页面内容，不打印。@author wuyc
        print('采集未启动或已停止：' + type(error).__name__ + '。请检查配置、Chrome及playwright依赖。')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
