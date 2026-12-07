"""OKX 公共实时报价，模拟账户不需要交易所密钥。@author wuyc"""
import math
import threading
import time
import requests


class Market:
    """校验合约和报价时间，不使用样例价格冒充实时行情。"""

    def __init__(self):
        self._cache, self._lock = {}, threading.Lock()

    def _public(self, path, params):
        """只访问固定的OKX公共接口。"""
        response = requests.get('https://www.okx.com' + path, params=params, timeout=12)
        response.raise_for_status()
        body = response.json()
        if body.get('code') != '0' or not body.get('data'):
            raise ValueError('OKX 未提供该合约数据，请检查是否为受支持的USDT永续合约')
        return body['data'][0]

    def instrument(self, symbol):
        """读取真实合约乘数与最小下单步长；XAU不擅自映射成其他资产。"""
        with self._lock:
            cached = self._cache.get(('instrument', symbol))
        if cached and time.time() - cached[0] < 300:
            return cached[1]
        value = self._public('/api/v5/public/instruments', {'instType': 'SWAP', 'instId': symbol})
        if value.get('state') != 'live' or value.get('ctValCcy') != symbol.split('-')[0] or value.get('settleCcy') != 'USDT':
            raise ValueError('只支持已上线、以标的币计量、USDT结算的线性永续合约')
        result = {'quantum': float(value['ctVal']) * float(value['lotSz']),
                  'minimum': float(value['ctVal']) * float(value['minSz']),
                  'contract_value': float(value['ctVal']), 'lot_size': float(value['lotSz'])}
        with self._lock:
            self._cache[('instrument', symbol)] = (time.time(), result)
        return result

    def quote(self, symbol):
        """返回最近20秒内的买一卖一和最新价，过期即拒绝成交。"""
        with self._lock:
            cached = self._cache.get(('quote', symbol))
        if cached and time.time() - cached[0] < 3 and time.time() - cached[1]['timestamp'] < 20:
            return dict(cached[1])
        data = self._public('/api/v5/market/ticker', {'instId': symbol})
        result = {'symbol': symbol, 'last': float(data['last']), 'bid': float(data['bidPx']),
                  'ask': float(data['askPx']), 'timestamp': int(data['ts']) / 1000,
                  'source': 'OKX', **self.instrument(symbol)}
        if any(not math.isfinite(result[key]) or result[key] <= 0 for key in ('last', 'bid', 'ask')):
            raise ValueError('OKX 返回无效价格')
        if not -5 <= time.time() - result['timestamp'] <= 20:
            raise ValueError('OKX 报价已过期，暂停成交并等待新报价')
        with self._lock:
            self._cache[('quote', symbol)] = (time.time(), result)
        return dict(result)
