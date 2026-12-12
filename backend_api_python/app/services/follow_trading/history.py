"""从 OKX 获取已收盘分钟行情，缓存与跟单账本隔离。 @author wuyc"""
import math
from contextlib import closing
import sqlite3
import time
from pathlib import Path

import requests


class HistoryMarket:
    """固定行情来源，不接收用户提供的主机或价格。 @author wuyc"""

    def __init__(self, market, path):
        self.market, self.path = market, Path(str(path) + '.history.sqlite3')
        with closing(sqlite3.connect(self.path, timeout=20)) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS candles(symbol TEXT, ts INTEGER, o REAL, h REAL, l REAL, c REAL, PRIMARY KEY(symbol,ts))')
        self.path.chmod(0o600)

    def candles(self, symbol, start, end):
        """按分钟完整校验区间；缺页、缺分钟或未收盘数据不冒充成交依据。 @author wuyc"""
        self.market.instrument(symbol)
        start, end = int(start), int(end)
        if start % 60 or end % 60 or not 0 < end-start <= 31*86400:
            raise ValueError('历史行情范围必须按分钟对齐且不超过31天')
        with closing(sqlite3.connect(self.path, timeout=20)) as db, db:
            rows = {r[0]: tuple(r) for r in db.execute('SELECT ts,o,h,l,c FROM candles WHERE symbol=? AND ts>=? AND ts<?', (symbol, start, end))}
        cursor = end*1000
        for _ in range(160):
            missing = [t for t in range(start, end, 60) if t not in rows]
            if not missing:
                return [rows[t] for t in range(start, end, 60)]
            # 每页从最新缺失分钟向过去翻页，已经缓存的完整区间无需重新请求。 @author wuyc
            cursor = min(cursor, (max(missing)+60)*1000)
            response = requests.get('https://www.okx.com/api/v5/market/history-candles',
                                    params={'instId': symbol, 'bar': '1m', 'after': str(cursor), 'limit': '300'}, timeout=20)
            response.raise_for_status()
            payload = response.json()
            if payload.get('code') != '0' or not payload.get('data'):
                raise ValueError('OKX 未提供完整历史行情，该区间不纳入胜率')
            batch, oldest = [], cursor
            for row in payload['data']:
                ts = int(row[0])//1000
                oldest = min(oldest, int(row[0]))
                if len(row) < 9 or str(row[8]) != '1' or not start <= ts < end:
                    continue
                prices = tuple(float(v) for v in row[1:5])
                o, h, l, c = prices
                if ts % 60 or any(not math.isfinite(v) or v <= 0 for v in prices) or not l <= min(o,c) <= max(o,c) <= h:
                    raise ValueError('OKX 历史K线内容校验失败')
                rows[ts] = (ts, *prices)
                batch.append((symbol, ts, *prices))
            with closing(sqlite3.connect(self.path, timeout=20)) as db, db:
                db.executemany('INSERT OR REPLACE INTO candles VALUES(?,?,?,?,?,?)', batch)
            if oldest >= cursor or oldest <= start*1000:
                break
            cursor = oldest
            time.sleep(.12)
        if any(t not in rows for t in range(start, end, 60)):
            raise ValueError('OKX 历史分钟行情存在缺口，该标的暂不统计')
        return [rows[t] for t in range(start, end, 60)]
