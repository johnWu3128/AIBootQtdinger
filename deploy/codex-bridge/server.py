"""仅在容器网络提供官方Codex账号授权和文本推理。@author wuyc"""
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import time

AUTH_URL = 'https://auth.openai.com/codex/device'
HOME = Path(os.environ.get('CODEX_HOME', '/codex-home'))
HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
TOKEN_PATH = Path(os.environ.get('CODEX_BRIDGE_TOKEN_FILE', '/run/codex-bridge/token'))
TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
if not TOKEN_PATH.exists():
    TOKEN_PATH.write_text(secrets.token_urlsafe(48), encoding='ascii')
    os.chmod(TOKEN_PATH, 0o640)
TOKEN = TOKEN_PATH.read_text(encoding='ascii').strip()
lock = threading.RLock()
inference_lock = threading.BoundedSemaphore(2)
login_process = None
login_result = {'state': 'idle'}
status_cache = (0, False)


def command(*args):
    """固定官方提供商和文件凭据库，不继承API Key登录。"""
    return ['codex', '-c', 'cli_auth_credentials_store="file"', '-c', 'forced_login_method="chatgpt"', *args]


def logged_in():
    """只返回授权是否有效，不回显令牌或账号标识。"""
    global status_cache
    with lock:
        if time.monotonic() - status_cache[0] < 5:
            return status_cache[1]
        result = subprocess.run(command('login', 'status'), capture_output=True, text=True, timeout=10)
        ready = result.returncode == 0 and 'chatgpt' in (result.stdout + result.stderr).lower()
        status_cache = (time.monotonic(), ready)
        return ready


def start_login():
    """设备码由官方CLI生成；浏览器在OpenAI域名完成授权。"""
    global login_process, login_result
    with lock:
        if logged_in():
            return {'state': 'authorized', 'logged_in': True}
        if login_process is not None and login_process.poll() is None:
            return dict(login_result)
        login_result = {'state': 'starting', 'verification_url': AUTH_URL}
        login_process = subprocess.Popen(command('login', '--device-auth'), stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, bufsize=1)
        process = login_process

        def collect():
            """仅提取一次性设备码，丢弃其余CLI输出。"""
            global login_result, status_cache
            for line in process.stdout:
                clean = re.sub(r'\x1b\[[0-9;]*m', '', line)
                found = re.search(r'\b[A-Z0-9]{4,6}-[A-Z0-9]{4,6}\b', clean)
                if found:
                    with lock:
                        login_result = {'state': 'waiting', 'verification_url': AUTH_URL,
                                        'user_code': found.group(), 'expires_at': time.time() + 900}
            code = process.wait()
            with lock:
                status_cache = (0, False)
                login_result = {'state': 'authorized' if code == 0 else 'failed'}
        threading.Thread(target=collect, daemon=True).start()
        return dict(login_result)


def infer(payload):
    """在空目录运行无项目工具的只读推理，不挂载项目或交易凭据。"""
    if not logged_in():
        raise ValueError('请先完成Codex账号授权')
    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages or len(messages) > 150:
        raise ValueError('消息格式无效')
    for message in messages:
        if not isinstance(message, dict) or message.get('role') not in ('system', 'developer', 'user', 'assistant') or not isinstance(message.get('content'), str):
            raise ValueError('备用通道仅支持文本消息')
    if not inference_lock.acquire(blocking=False):
        raise ValueError('Codex备用通道忙，请稍后重试')
    try:
        with tempfile.TemporaryDirectory(prefix='codex-text-') as directory:
            output = Path(directory) / 'answer.txt'
            args = command('exec', '--ignore-user-config', '--ephemeral', '--skip-git-repo-check',
                           '--sandbox', 'read-only', '--color', 'never', '-C', directory,
                           '-c', 'model_provider="openai"', '-c', 'web_search="disabled"',
                           '-c', 'project_doc_max_bytes=0', '-c', 'features.shell_tool=false',
                           '-c', 'features.code_mode_host=false', '-c', 'features.code_mode=false',
                           '-c', 'features.apply_patch_freeform=false', '-c', 'features.view_image=false',
                           '-c', 'features.image_generation=false', '-c', 'features.multi_agent=false',
                           '-c', 'features.multi_agent_v2=false', '-c', 'features.plugins=false',
                           '-c', 'features.hooks=false', '-c', 'features.apps=false',
                           '-o', str(output), '-')
            model = os.environ.get('CODEX_FALLBACK_MODEL', '').strip()
            if model:
                args[args.index('-o'):args.index('-o')] = ['-m', model]
            prompt = ('你是网站的纯文本AI引擎。只回答下列消息，不调用工具、不访问文件、不执行命令。'
                      '按role理解系统指令和用户问题，输出最终答案，不描述执行过程。\n' +
                      ('本次要求仅输出有效JSON对象。\n' if payload.get('json_mode') else '') +
                      json.dumps(messages, ensure_ascii=False))
            result = subprocess.run(args, input=prompt, capture_output=True, text=True, timeout=180)
            if result.returncode != 0 or not output.exists():
                raise ValueError('Codex请求失败，请检查授权、账号额度和网络')
            answer = output.read_text(encoding='utf-8').strip()
            if not answer or len(answer) > 500000:
                raise ValueError('Codex返回为空或过大')
            return {'answer': answer, 'provider': 'codex-chatgpt'}
    finally:
        inference_lock.release()


class Handler(BaseHTTPRequestHandler):
    """内部接口使用随机令牌；不对宿主机发布服务端口。"""

    def log_message(self, *args):
        """不记录设备码、消息、请求头。"""

    def handle_request(self):
        global login_result, status_cache
        if not hmac.compare_digest(self.headers.get('Authorization', ''), 'Bearer ' + TOKEN):
            self.reply(401, {'error': 'unauthorized'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length < 0 or length > 1000000:
                raise ValueError('请求过大')
            payload = json.loads(self.rfile.read(length)) if length else {}
            if self.command == 'GET' and self.path == '/status':
                with lock:
                    result = {'logged_in': logged_in(), **login_result}
                    if result['logged_in']:
                        result = {'logged_in': True, 'state': 'authorized'}
            elif self.command == 'POST' and self.path == '/login':
                result = start_login()
            elif self.command == 'POST' and self.path == '/logout':
                with lock:
                    if login_process is not None and login_process.poll() is None:
                        login_process.terminate()
                    subprocess.run(command('logout'), capture_output=True, timeout=15)
                    login_result = {'state': 'idle'}
                    status_cache = (0, False)
                    result = {'logged_in': False, 'state': 'idle'}
            elif self.command == 'POST' and self.path == '/infer':
                result = infer(payload)
            else:
                self.reply(404, {'error': 'not found'})
                return
            self.reply(200, result)
        except ValueError as exc:
            self.reply(400, {'error': str(exc)[:160]})
        except Exception:
            self.reply(503, {'error': 'Codex服务暂不可用'})

    def reply(self, status, payload):
        """仅输出UTF-8 JSON并禁止缓存授权页面状态。"""
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = handle_request
    do_POST = handle_request


if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', 8091), Handler).serve_forever()
