"""跨 Windows/Linux 的持久化存储，所有写入使用数据库事务。@author wuyc"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid


DEFAULTS = {
    'initial_balance': 10000.0, 'margin_pct': 2.0, 'max_leverage': 5.0,
    'max_exposure_pct': 30.0, 'max_slippage_pct': 2.0, 'fee_rate': 0.0005,
    'slippage': 0.0002, 'signal_ttl_seconds': 180, 'pending_ttl_seconds': 86400,
    'default_stop_pct': 3.0, 'stats_timezone': 'Asia/Shanghai',
    'paper_enabled': True, 'live_enabled': False, 'paused': False,
    'credential_id': None,
}


class Store:
    """独立 SQLite WAL 账本；唯一信号键和立即事务防止重复成交。"""

    def __init__(self, path=None):
        self.path = Path(path or os.getenv('FOLLOW_DB_PATH', 'data/follow-trading.sqlite3'))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.tx() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS ft_objects (
                id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
                source_id TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '', data TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS ft_lookup ON ft_objects(user_id,kind,source_id,mode,status)')
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @contextmanager
    def tx(self):
        """以立即写锁串行化账本修改，异常自动回滚。"""
        db = sqlite3.connect(str(self.path), timeout=20, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA busy_timeout=20000')
        db.execute('BEGIN IMMEDIATE')
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def get(self, db, user_id, object_id):
        """读取当前用户拥有的对象。"""
        row = db.execute('SELECT data FROM ft_objects WHERE id=? AND user_id=?',
                         (str(object_id), int(user_id))).fetchone()
        return json.loads(row['data']) if row else None

    def put(self, db, user_id, kind, data):
        """保存对象并保留创建时间，禁止跨用户覆盖同名主键。"""
        item = dict(data)
        item.setdefault('id', uuid.uuid4().hex)
        existing = self.get(db, user_id, item['id'])
        if existing:
            item['created_at'] = existing['created_at']
        item.setdefault('created_at', time.time())
        item['updated_at'] = time.time()
        result = db.execute('''INSERT INTO ft_objects VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET data=excluded.data,status=excluded.status,
            source_id=excluded.source_id,mode=excluded.mode,updated_at=excluded.updated_at
            WHERE ft_objects.user_id=excluded.user_id AND ft_objects.kind=excluded.kind''',
            (item['id'], int(user_id), kind, item.get('source_id', ''), item.get('mode', ''),
             item.get('status', ''), json.dumps(item, ensure_ascii=False, allow_nan=False),
             item['created_at'], item['updated_at']))
        if result.rowcount != 1:
            raise ValueError('对象类型或归属不匹配')
        return item

    def list(self, db, user_id, kind, source_id=None, mode=None, status=None, limit=500):
        """使用固定列名和参数化条件检索用户记录。"""
        sql, params = 'SELECT data FROM ft_objects WHERE user_id=? AND kind=?', [int(user_id), kind]
        for key, value in [('source_id', source_id), ('mode', mode), ('status', status)]:
            if value is not None:
                sql += ' AND ' + key + '=?'
                params.append(value)
        sql += ' ORDER BY created_at DESC LIMIT ?'
        params.append(int(limit))
        return [json.loads(row['data']) for row in db.execute(sql, params).fetchall()]

    def settings(self, db, user_id):
        """读取配置并兼容以后新增的默认项。"""
        return {**DEFAULTS, **(self.get(db, user_id, f'config:{user_id}') or {})}

    def ensure_user(self, db, user_id):
        """创建默认频道；未绑定真实频道ID前不会监听。"""
        for key, title, parser in [('aoying', '熬鹰-实盘24小时监控', 'aoying'),
                                   ('sanma', '三马哥VIP频道', 'sanma')]:
            oid = f'channel:{user_id}:{key}'
            if not self.get(db, user_id, oid):
                self.put(db, user_id, 'channel', {
                    'id': oid, 'title': title, 'parser': parser, 'entity_id': '',
                    'enabled': False, 'auto_paper': True, 'auto_live': False,
                    'cursor': 0, 'activated_at': 0,
                })
