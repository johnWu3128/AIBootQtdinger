"""币安行情的独立模拟账本；私有接口仅允许读取余额。@author wuyc"""
import hashlib
import hmac
import json
import math
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlencode

import requests

from .engine import FollowEngine, finite
from .store import Store


class BinanceMarket:
    """仅使用固定币安官方 USDT 永续公共行情接口。@author wuyc"""

    BASE = 'https://fapi.binance.com'

    def __init__(self):
        self.cache = {}
        self.lock = threading.Lock()

    def public(self, path, params=None):
        """拒绝跳转，防止将固定官方接口变成任意代理。@author wuyc"""
        response = requests.get(self.BASE + path, params=params, timeout=10, allow_redirects=False)
        if response.status_code != 200:
            raise ValueError('币安行情暂不可用，请检查服务所在地区及网络；未使用替代价格')
        return response.json()

    def quote(self, symbol):
        """按买卖一价撮合，校验时间、数量步长和最小名义价值。@author wuyc"""
        if not re.fullmatch(r'[A-Z0-9]{2,12}-USDT-SWAP', str(symbol)):
            raise ValueError('只支持币安已上线的USDT线性永续合约')
        now = time.time()
        with self.lock:
            cached = self.cache.get(symbol)
            instruments = self.cache.get('instruments')
        if cached and now - cached[0] < 2 and -5 <= now - cached[1]['timestamp'] <= 20:
            return dict(cached[1])
        if not instruments or now - instruments[0] > 300:
            values = self.public('/fapi/v1/exchangeInfo')['symbols']
            instruments = (time.time(), {x['symbol']: x for x in values})
            with self.lock:
                self.cache['instruments'] = instruments
        native = symbol.replace('-USDT-SWAP', 'USDT')
        item = instruments[1].get(native, {})
        if item.get('status') != 'TRADING' or item.get('contractType') != 'PERPETUAL' or item.get('marginAsset') != 'USDT':
            raise ValueError('币安没有该USDT永续合约，不将其映射成其他资产')
        tick = self.public('/fapi/v1/ticker/bookTicker', {'symbol': native})
        bid, ask = float(tick['bidPrice']), float(tick['askPrice'])
        stamp = float(tick['time']) / 1000
        if any(not math.isfinite(x) or x <= 0 for x in (bid, ask, stamp)) or bid > ask:
            raise ValueError('币安报价无效，停止本次模拟撮合')
        if not -5 <= time.time() - stamp <= 20:
            raise ValueError('币安报价已过期或服务器时钟偏差，停止本次模拟撮合')
        filters = {x['filterType']: x for x in item['filters']}
        lot = filters['LOT_SIZE']
        step, minimum = float(lot['stepSize']), float(lot['minQty'])
        if not math.isfinite(step) or step <= 0 or not math.isfinite(minimum) or minimum <= 0:
            raise ValueError('币安数量规则无效')
        notional = float(filters.get('MIN_NOTIONAL', {}).get('notional', 0))
        result = {'symbol': symbol, 'last': (bid + ask) / 2, 'bid': bid, 'ask': ask,
                  'timestamp': stamp, 'source': 'Binance', 'quantum': step,
                  'minimum': max(minimum, math.ceil(notional / min(bid, ask) / step) * step),
                  'contract_value': 1.0, 'lot_size': step}
        with self.lock:
            self.cache[symbol] = (time.time(), result)
        return dict(result)


def account_balance(user_id, credential_id):
    """读取本人保存的币安合约USDT余额，不创建或修改任何交易。@author wuyc"""
    from app.services.exchange_execution import _load_credential_config
    cfg = _load_credential_config(int(credential_id), user_id=int(user_id))
    if str(cfg.get('exchange_id') or cfg.get('exchangeId', '')).lower() not in ('binance', 'binanceusdm'):
        raise ValueError('请选择本人保存的币安账户凭证')
    key = cfg.get('api_key') or cfg.get('apiKey')
    secret = cfg.get('secret_key') or cfg.get('secret') or cfg.get('secretKey')
    if not key or not secret:
        raise ValueError('币安凭证不完整，请在原网站账户设置中保存只读凭证')
    stamp = requests.get(BinanceMarket.BASE + '/fapi/v1/time', timeout=10, allow_redirects=False)
    if stamp.status_code != 200:
        raise ValueError('币安时间接口不可用')
    params = {'timestamp': int(stamp.json()['serverTime']), 'recvWindow': 5000}
    params['signature'] = hmac.new(str(secret).encode(), urlencode(params).encode(), hashlib.sha256).hexdigest()
    response = requests.get(BinanceMarket.BASE + '/fapi/v3/balance', params=params,
                            headers={'X-MBX-APIKEY': str(key)}, timeout=10, allow_redirects=False)
    if response.status_code != 200:
        raise ValueError('币安只读余额获取失败，请核对合约读取权限、IP白名单和所在地区')
    rows = response.json()
    if not isinstance(rows, list):
        raise ValueError('币安没有返回合约余额列表')
    usdt = next((x for x in rows if x.get('asset') == 'USDT'), {})
    return {'balance': finite(usdt.get('balance', 0), '合约USDT余额', 0, 1e12),
            'available_balance': finite(usdt.get('availableBalance', 0), '可用USDT余额', 0, 1e12),
            'read_at': time.time(), 'credential_id': int(credential_id)}


class BinancePaper:
    """复用成熟撮合逻辑，账本、来源与OKX完全隔离。@author wuyc"""

    def __init__(self, main_engine, store=None, market=None):
        path = Path(main_engine.store.path).with_name('binance-paper.sqlite3')
        self.main = main_engine
        self.engine = FollowEngine(store or Store(path), market or BinanceMarket())
        self.lock = threading.RLock()
        self.last_error = ''

    def config(self, user_id):
        """返回本人模拟设置，默认关闭自动跟随。@author wuyc"""
        with self.engine.store.tx() as db:
            return self.engine.store.get(db, user_id, f'binance_config:{user_id}') or {
                'enabled': False, 'source_id': '', 'activated_at': 0, 'funding': 'manual'}

    def save(self, user_id, data):
        """显式开启后仅接收新消息，余额快照只能初始化一次。@author wuyc"""
        with self.lock:
            cfg = self.config(user_id)
            was_enabled = cfg['enabled']
            source_id = str(data.get('source_id') or cfg['source_id'])
            with self.main.store.tx() as db:
                source = self.main.store.get(db, user_id, source_id)
            if not source or not any(x in source.get('title', '') for x in ('鎏渊', '鎏淵')) or 'parser' not in source:
                raise ValueError('请先在Telegram接入中绑定鎏渊频道，再选择该来源')
            enabled = data.get('enabled', cfg['enabled'])
            if not isinstance(enabled, bool):
                raise ValueError('模拟跟随开关必须为布尔值')
            with self.engine.store.tx() as db:
                used = bool(self.engine.store.list(db, user_id, 'wallet')) or bool(self.engine.store.list(db, user_id, 'signal'))
            if used and cfg['source_id'] != source_id:
                raise ValueError('已开始记账的来源不能替换，避免混淆历史归属')
            if used and ('funding' in data or 'initial_balance' in data or 'credential_id' in data):
                raise ValueError('模拟已初始化，不能覆盖原始本金或账户快照')
            changes = {k: data[k] for k in ('margin_pct', 'max_leverage', 'fee_rate', 'slippage') if k in data}
            if not used:
                funding = data.get('funding', cfg.get('funding', 'manual'))
                if funding not in ('manual', 'account'):
                    raise ValueError('请选择手动本金或币安账户余额快照')
                if funding == 'account':
                    snapshot = account_balance(user_id, data.get('credential_id') or cfg.get('credential_id'))
                    changes['initial_balance'] = finite(snapshot['available_balance'], '账户可用余额', 10, 1e9)
                    cfg.update(snapshot=snapshot, credential_id=snapshot['credential_id'])
                elif 'initial_balance' in data:
                    changes['initial_balance'] = data['initial_balance']
                cfg['funding'] = funding
            changes.update(paused=not enabled, live_enabled=False, paper_enabled=True)
            self.engine.save_settings(user_id, changes)
            with self.engine.store.tx() as db:
                self.engine.store.put(db, user_id, 'channel', {
                    **source, 'parser': 'aoying', 'enabled': True, 'auto_paper': True, 'auto_live': False})
                cfg.update(id=f'binance_config:{user_id}', source_id=source_id, enabled=enabled)
                if enabled and not was_enabled:
                    cfg['activated_at'] = time.time()
                self.engine.store.put(db, user_id, 'binance_config', cfg)
                # 初始化余额即形成不可改写的本金记录，后续只由模拟成交改变。@author wuyc
                self.engine.wallet(db, user_id, source_id, 'paper', self.engine.store.settings(db, user_id))
            return cfg

    def tick(self):
        """按老师发送时间处理，重复、旧消息及编辑消息不重复开单。@author wuyc"""
        with self.lock:
            with self.engine.store.tx() as db:
                users = [int(x[0]) for x in db.execute("SELECT DISTINCT user_id FROM ft_objects WHERE kind='binance_config'")]
            for user_id in users:
                cfg = self.config(user_id)
                if not cfg['enabled']:
                    continue
                try:
                    with self.main.store.tx() as db:
                        rows = db.execute("""SELECT data FROM ft_objects WHERE user_id=? AND kind='signal' AND source_id=?
                            AND json_extract(data,'$.message_time')>=?
                            ORDER BY json_extract(data,'$.message_time'), CAST(json_extract(data,'$.message_id') AS INTEGER) LIMIT 5000""",
                            (user_id, cfg['source_id'], max(cfg['activated_at'], time.time() - self.engine.settings(user_id)['signal_ttl_seconds']))).fetchall()
                        messages = [json.loads(x[0]) for x in rows]
                    for msg in messages:
                        if msg['message_time'] < cfg['activated_at']:
                            continue
                        self.engine.ingest(user_id, cfg['source_id'], msg['message_id'], msg['text'],
                                           timestamp=msg['message_time'], historical=msg.get('historical', False),
                                           edited=bool(msg.get('revisions')), reply_to=msg.get('reply_to'),
                                           origin='binance_paper', auto=True)
                    self.last_error = ''
                except Exception:
                    self.last_error = '币安模拟消息处理未完成，请检查来源、行情与待核对消息'
            self.engine.tick()

    def state(self, user_id, period='day'):
        """汇总完整交易的胜负及净盈亏，部分平仓不重复计数。@author wuyc"""
        result = self.engine.state(user_id, period, 'paper')
        with self.engine.store.tx() as db:
            cycles = self.engine.store.list(db, user_id, 'cycle', mode='paper', limit=100000)
        summary = {'closed': len(cycles), 'wins': sum(x['outcome'] == 'win' for x in cycles),
                   'losses': sum(x['outcome'] == 'loss' for x in cycles),
                   'flat': sum(x['outcome'] == 'flat' for x in cycles),
                   'net_pnl': sum(x['net_pnl'] for x in cycles), 'fees': sum(x['fees'] for x in cycles)}
        summary['win_rate'] = summary['wins'] / summary['closed'] * 100 if cycles else None
        with self.main.store.tx() as db:
            sources = self.main.store.list(db, user_id, 'channel')
        result.update(config=self.config(user_id), summary=summary, trades=cycles[:200],
                      sources=[x for x in sources if any(n in x.get('title', '') for n in ('鎏渊', '鎏淵'))],
                      exchange='Binance', last_error=self.last_error)
        return result
