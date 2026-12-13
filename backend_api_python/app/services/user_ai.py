"""用户私有AI配置、加密存储与后台任务身份传递。@author wuyc"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import inspect
import json
from urllib.parse import urlsplit

from flask import g, has_request_context
from app.utils.db import get_db_connection
from app.utils.credential_crypto import encrypt_credential_blob, decrypt_credential_blob

_owner = ContextVar('ai_owner', default=None)
PROVIDERS = ('custom', 'openrouter', 'openai', 'google', 'deepseek', 'grok', 'minimax')


class AIConfigurationError(ValueError):
    """配置或身份不完整时阻断模型请求。@author wuyc"""


def current_owner(explicit=None):
    """优先使用已认证请求身份，后台任务必须显式携带所属用户。@author wuyc"""
    if has_request_context() and getattr(g, 'user_id', None):
        return int(g.user_id)
    value = explicit if explicit is not None else _owner.get()
    return int(value) if value else None


@contextmanager
def ai_owner(user_id):
    """上下文按线程/异步任务隔离，退出时恢复，禁止写入共享单例。@author wuyc"""
    token = _owner.set(current_owner(user_id))
    try:
        yield
    finally:
        _owner.reset(token)


def owned_ai(fn):
    """将服务方法的user_id传入统一模型入口，包括无请求的后台执行。@author wuyc"""
    signature = inspect.signature(fn)
    @wraps(fn)
    def wrapped(*args, **kwargs):
        bound = signature.bind(*args, **kwargs)
        owner = current_owner(bound.arguments.get('user_id'))
        bound.arguments['user_id'] = owner
        with ai_owner(owner):
            return fn(*bound.args, **bound.kwargs)
    return wrapped


def ensure_table():
    """兼容已有部署，幂等建立独立配置表，不改管理员环境变量。@author wuyc"""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('''CREATE TABLE IF NOT EXISTS qd_user_ai_config (
            user_id INTEGER PRIMARY KEY REFERENCES qd_users(id) ON DELETE CASCADE,
            encrypted_config TEXT NOT NULL, updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
        cur.close()
        db.commit()


def identity(user_id):
    """每次读取数据库中的真实角色和状态，不相信客户端传入角色。@author wuyc"""
    if not user_id:
        raise AIConfigurationError('缺少AI任务所属用户，已停止调用；请在系统配置中设置模型')
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT id, username, role, status FROM qd_users WHERE id=%s', (int(user_id),))
        row = cur.fetchone()
        cur.close()
    if not row or row.get('status') != 'active':
        raise AIConfigurationError('当前账号不可使用AI模型')
    return dict(row)


def load_config(user_id):
    """仅加载指定用户的密文；普通用户永不回退到服务器配置。@author wuyc"""
    user = identity(user_id)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT encrypted_config FROM qd_user_ai_config WHERE user_id=%s', (int(user_id),))
        row = cur.fetchone()
        cur.close()
    if row:
        return json.loads(decrypt_credential_blob(row['encrypted_config'])), user
    if user['role'] == 'admin':
        return None, user
    raise AIConfigurationError('请先在「系统配置 → 我的AI模型」配置自己的模型和API密钥')


def validate_config(data, previous=None):
    """白名单校验；密钥留空表示保留，显式清除才删除，禁止地址携带凭据。@author wuyc"""
    previous = previous or {}
    if not isinstance(data, dict):
        raise AIConfigurationError('配置格式不正确')
    result = {}
    for key in ('provider', 'base_url', 'model', 'code_model'):
        value = data.get(key, '')
        if not isinstance(value, str) or len(value) > (1024 if key == 'base_url' else 200):
            raise AIConfigurationError('模型配置字段格式不正确')
        result[key] = value.strip()
    if result['provider'] not in PROVIDERS or not result['model']:
        raise AIConfigurationError('请选择服务商并填写模型名称')
    url = urlsplit(result['base_url'])
    if (url.scheme not in ('https', 'http') or not url.hostname or url.username or url.password
            or url.query or url.fragment):
        raise AIConfigurationError('请填写不含账号、查询参数的HTTP或HTTPS接口地址')
    result['base_url'] = result['base_url'].rstrip('/')
    key = data.get('api_key', '')
    if not isinstance(key, str) or len(key) > 4096:
        raise AIConfigurationError('API密钥格式不正确')
    if any(c in key for c in ('\r', '\n')):
        raise AIConfigurationError('API密钥不能包含换行')
    result['api_key'] = '' if data.get('clear_api_key') is True else (key.strip() or previous.get('api_key', ''))
    if not result['api_key'] and result['provider'] != 'custom':
        raise AIConfigurationError('请填写自己的API密钥')
    return result


def save_config(user_id, data):
    """以用户ID作为唯一键加密保存，请求中的其他用户ID一律不参与存储。@author wuyc"""
    identity(user_id)
    try:
        previous, _ = load_config(user_id)
    except AIConfigurationError:
        previous = None
    if previous is None and identity(user_id)['role'] == 'admin':
        from app.services.llm import LLMService
        previous = {'api_key': LLMService(system=True).get_api_key()}
    config = validate_config(data, previous)
    encrypted = encrypt_credential_blob(json.dumps(config))
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('''INSERT INTO qd_user_ai_config(user_id, encrypted_config) VALUES(%s,%s)
            ON CONFLICT(user_id) DO UPDATE SET encrypted_config=EXCLUDED.encrypted_config, updated_at=CURRENT_TIMESTAMP''',
                    (int(user_id), encrypted))
        cur.close()
        db.commit()
    return config


def public_config(config, source='personal'):
    """返回可编辑的非敏感字段，永不回传完整密钥。@author wuyc"""
    return {**{key: config.get(key, '') for key in ('provider', 'base_url', 'model', 'code_model')},
            'has_api_key': bool(config.get('api_key')), 'configured': True, 'source': source}


def seed_existing_model(username):
    """仅供可信部署流程迁移指定账号，不覆盖已有私有配置，不返回密钥。@author wuyc"""
    from app.services.llm import LLMService
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT id, username, role, status FROM qd_users WHERE username=%s', (username,))
        user = cur.fetchone()
        cur.close()
    if not user or user['status'] != 'active':
        raise AIConfigurationError('指定的迁移账号不存在或不可用')
    service = LLMService(system=True)
    config = validate_config({'provider': service.provider.value, 'base_url': service.get_base_url(),
        'model': service.get_default_model(), 'code_model': service.get_code_generation_model(),
        'api_key': service.get_api_key()})
    encrypted = encrypt_credential_blob(json.dumps(config))
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('INSERT INTO qd_user_ai_config(user_id, encrypted_config) VALUES(%s,%s) ON CONFLICT(user_id) DO NOTHING',
                    (user['id'], encrypted))
        cur.close()
        db.commit()
    return {'user_id': user['id'], 'configured': True}
