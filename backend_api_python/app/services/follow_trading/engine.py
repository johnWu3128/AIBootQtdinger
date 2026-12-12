"""按来源隔离的跟单状态机和持久化模拟撮合。@author wuyc"""
from collections import defaultdict
from datetime import datetime, timedelta
import hashlib
import json
import math
import threading
import time
from zoneinfo import ZoneInfo

from .store import Store, DEFAULTS
from .parser import parse_message, link_sanma_context, same_sanma_plan, signal_order
from .market import Market


def stable_id(*parts):
    """生成可重试且不会重复开单的内部主键。"""
    return hashlib.sha256(':'.join(map(str, parts)).encode()).hexdigest()[:32]


def finite(value, name, minimum=0, maximum=1e12):
    """统一拒绝NaN、无穷值和越界资金参数。"""
    try:
        if isinstance(value, bool):
            raise ValueError()
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(name + '必须是有效数字') from None
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(name + '超出允许范围')
    return value


class FollowEngine:
    """事务内更新订单、持仓、资金和交易周期；行情请求在事务外完成。"""

    def __init__(self, store=None, market=None):
        self.store, self.market = store or Store(), market or Market()
        self.last_tick, self.last_error = 0, ''
        self._start_lock = threading.Lock()

    def settings(self, user_id):
        """获取非敏感跟单配置。"""
        with self.store.tx() as db:
            self.store.ensure_user(db, user_id)
            return self.store.settings(db, user_id)

    def save_settings(self, user_id, changes):
        """更新模拟参数；资金变更仅作用于此后新建的钱包，不能改写历史。"""
        bounds = {'initial_balance': (10, 1e9), 'margin_pct': (.01, 30),
                  'max_leverage': (1, 20), 'max_exposure_pct': (1, 80),
                  'max_slippage_pct': (.01, 10), 'fee_rate': (0, .02),
                  'slippage': (0, .02), 'signal_ttl_seconds': (10, 3600),
                  'pending_ttl_seconds': (60, 604800), 'default_stop_pct': (.1, 30)}
        clean = {}
        for key, value in changes.items():
            if key in bounds:
                clean[key] = finite(value, key, *bounds[key])
            elif key in ('paused', 'paper_enabled', 'live_enabled'):
                if not isinstance(value, bool):
                    raise ValueError(key + '必须是布尔值')
                clean[key] = value
            elif key == 'stats_timezone':
                ZoneInfo(str(value))
                clean[key] = str(value)
            elif key == 'credential_id':
                clean[key] = int(value) if value else None
        if clean.get('live_enabled'):
            from .live import validate_live_configuration
            validate_live_configuration(user_id, clean.get('credential_id') or self.settings(user_id).get('credential_id'))
        with self.store.tx() as db:
            settings = self.store.settings(db, user_id)
            settings.update(clean)
            settings['id'] = f'config:{user_id}'
            self.store.put(db, user_id, 'config', settings)
            return settings

    def save_channel(self, user_id, data):
        """绑定唯一频道ID，启用时设定起始时间，防止历史信号补开仓。"""
        with self.store.tx() as db:
            self.store.ensure_user(db, user_id)
            channel = self.store.get(db, user_id, data.get('id', ''))
            if data.get('id') and (channel is None or 'parser' not in channel):
                raise ValueError('监控来源不存在')
            if channel is None:
                channel = {'title': '', 'entity_id': '', 'parser': 'auto', 'enabled': False,
                           'auto_paper': True, 'auto_live': False, 'cursor': 0, 'activated_at': 0}
            old_entity = channel['entity_id']
            for key in ('title', 'entity_id', 'parser'):
                if key in data:
                    channel[key] = str(data[key]).strip()[:160]
            if 'credential_id' in data:
                channel['credential_id'] = int(data['credential_id']) if data['credential_id'] else None
            if not channel['title'] or channel['parser'] not in ('auto', 'aoying', 'sanma'):
                raise ValueError('请填写频道名称并选择支持的解析器')
            if channel['entity_id'] and not str(channel['entity_id']).lstrip('-').isdigit():
                raise ValueError('请从已加入的聊天列表选择数字聊天ID')
            if channel['entity_id']:
                channel['entity_id'] = str(int(channel['entity_id']))
                if channel['entity_id'] == '0':
                    raise ValueError('聊天ID不能为0')
            if old_entity and old_entity != channel['entity_id']:
                raise ValueError('已绑定的来源不能更换聊天ID，请新增来源以保留历史统计归属')
            if channel['entity_id']:
                for other in self.store.list(db, user_id, 'channel'):
                    if other.get('id') != channel.get('id') and other.get('entity_id') == channel['entity_id']:
                        raise ValueError('该Telegram聊天已添加，请修改已有来源，避免重复跟单')
            for key in ('enabled', 'auto_paper', 'auto_live'):
                if key in data:
                    if not isinstance(data[key], bool):
                        raise ValueError('频道开关必须是布尔值')
                    if key == 'enabled' and data[key] and not channel['enabled']:
                        channel['activated_at'] = time.time()
                        channel['cursor'] = 0
                    channel[key] = data[key]
            if channel['enabled'] and not channel['entity_id']:
                raise ValueError('请先绑定真实Telegram频道ID')
            if channel['enabled']:
                web_binding = self.store.get(db, user_id, f"web_binding:{user_id}:{channel.get('id', '')}")
                if web_binding and web_binding.get('enabled'):
                    raise ValueError('该来源已启用网页版采集，请先停用，避免两条链路重复跟单')
            if channel.get('auto_live') and not self.store.settings(db, user_id)['live_enabled']:
                raise ValueError('请先完成实盘配置并显式开启实盘总开关')
            if channel.get('auto_live'):
                from .live import validate_live_configuration
                credential_id = channel.get('credential_id') or self.store.settings(db, user_id).get('credential_id')
                details = validate_live_configuration(user_id, credential_id)
                if not details['account_uid']:
                    raise ValueError('无法核实OKX账户UID，不能启用实盘')
                for other in self.store.list(db, user_id, 'channel'):
                    if other.get('id') != channel.get('id') and other.get('auto_live') and other.get('account_uid') == details['account_uid']:
                        raise ValueError('两位来源不能共用同一OKX子账户，请分配独立子账户')
                channel['account_uid'] = details['account_uid']
            return self.store.put(db, user_id, 'channel', channel)

    def ingest(self, user_id, source_id, message_id, text, timestamp=None, historical=False,
               edited=False, reply_to=None, origin='telegram', auto=True):
        """按发送时间关联原计划，乱序消息待核对，历史消息不补单。@author wuyc"""
        timestamp = float(timestamp or time.time())
        if not math.isfinite(timestamp) or timestamp > time.time() + 30:
            raise ValueError('消息时间无效')
        if not isinstance(text, str) or len(text) > 16000:
            raise ValueError('消息文本最多16000字')
        oid = stable_id('signal', user_id, source_id, message_id)
        with self.store.tx() as db:
            channel = self.store.get(db, user_id, source_id)
            if not channel or 'parser' not in channel:
                raise ValueError('频道不存在')
            previous = self.store.get(db, user_id, oid)
            if previous and previous['text'] == text:
                return previous
            settings = self.store.settings(db, user_id)
            parsed = parse_message(text, channel['parser'])
            if parsed.get('message_role') == 'opening' and not parsed.get('cancel_pending'):
                pending = self.store.list(db, user_id, 'order', source_id, status='pending')
                active = self.store.list(db, user_id, 'position', source_id, status='open')
                parents = {o.get('signal_id') for o in pending if o['symbol'] == parsed['symbol']}
                parents.update(p.get('signal_id') for p in active if p['symbol'] == parsed['symbol'])
                for parent in parents - {None, oid}:
                    prior = self.store.get(db, user_id, parent)
                    if prior and prior['message_time'] < timestamp and same_sanma_plan(parsed, prior['parsed']):
                        parsed.update(action='ignore', message_role='confirmation', legs=[], take_profits=[], stop_loss=None,
                                      requires_review=False, review_reasons=[], context_signal_id=prior['id'],
                                      context_message_time=prior['message_time'], summary='重复确认相同的在途计划，保留原挂单和保护条件，不重复开仓')
                        break
            if parsed.get('message_role') in ('confirmation', 'commentary'):
                earlier = [json.loads(r['data']) for r in db.execute("""SELECT data FROM ft_objects
                    WHERE user_id=? AND kind='signal' AND source_id=? AND id<>?
                    AND json_extract(data,'$.message_time')<? ORDER BY json_extract(data,'$.message_time') DESC LIMIT 200""",
                    (int(user_id), source_id, oid, timestamp))]
                for prior in earlier:
                    prior['parsed'] = parse_message(prior['text'], channel['parser'])
                link_sanma_context(parsed, earlier, timestamp, reply_to)
            age = time.time() - timestamp
            status = 'ignored' if parsed['action'] in ('ignore', 'snapshot') else 'ready'
            reason = parsed['summary']
            if parsed.get('requires_review'):
                status, reason = 'review', '；'.join(parsed['review_reasons'])
            if status == 'ready' and parsed.get('message_role') and db.execute("""SELECT 1 FROM ft_objects
                    WHERE user_id=? AND kind='signal' AND source_id=?
                    AND json_extract(data,'$.message_time')>?
                    AND json_extract(data,'$.parsed.action') NOT IN ('ignore','snapshot') LIMIT 1""",
                    (int(user_id), source_id, timestamp)).fetchone():
                status, reason = 'review', '较新的交易消息已到达，此条乱序消息只展示，需核对后再执行'
            if historical or age > settings['signal_ttl_seconds']:
                status, reason = 'historical', '历史/过期消息，只展示，不补开旧单'
            if edited or previous:
                status, reason = 'review', '消息被编辑，已有订单不重复执行，请确认差异'
            item = {'id': oid, 'source_id': source_id, 'message_id': str(message_id),
                    'text': text, 'parsed': parsed, 'status': status, 'reason': reason,
                    'message_time': timestamp, 'reply_to': reply_to, 'origin': origin,
                    'historical': bool(historical or age > settings['signal_ttl_seconds']),
                    'revisions': (previous or {}).get('revisions', [])[-9:],
                    'created_at': (previous or {}).get('created_at', time.time())}
            if previous:
                item['revisions'].append({'text': previous['text'], 'parsed': previous['parsed'],
                                          'status': previous['status'], 'at': time.time()})
            self.store.put(db, user_id, 'signal', item)
            should_execute = auto and status == 'ready' and (origin == 'manual' or channel['enabled'])
        if should_execute:
            for mode in ('paper', 'live'):
                if channel.get('auto_' + mode) and settings.get(mode + '_enabled'):
                    try:
                        self.execute(user_id, oid, mode=mode)
                    except Exception:
                        with self.store.tx() as db:
                            failed = self.store.get(db, user_id, oid)
                            failed.update(status='review', reason='自动执行未完成，请检查行情、风控及执行记录后确认')
                            self.store.put(db, user_id, 'signal', failed)
        with self.store.tx() as db:
            return self.store.get(db, user_id, oid)

    def wallet(self, db, user_id, source_id, mode, settings):
        """每个频道、每种运行方式分别分配初始本金。"""
        oid = stable_id('wallet', user_id, source_id, mode)
        wallet = self.store.get(db, user_id, oid)
        if wallet is None:
            wallet = self.store.put(db, user_id, 'wallet', {
                'id': oid, 'source_id': source_id, 'mode': mode,
                'initial_balance': settings['initial_balance'], 'cash': settings['initial_balance'],
                'realized_pnl': 0.0, 'fees': 0.0, 'status': 'active'})
        return wallet

    def execute(self, user_id, signal_id, mode='paper', approved=None):
        """创建一次性执行订单；人工确认也须通过新鲜度和账户风控。"""
        if mode not in ('paper', 'live'):
            raise ValueError('未知执行方式')
        with self.store.tx() as db:
            signal = self.store.get(db, user_id, signal_id)
            settings = self.store.settings(db, user_id)
            if not signal:
                raise ValueError('信号不存在')
            channel = self.store.get(db, user_id, signal['source_id']) or {}
            current_meaning = parse_message(signal['text'], channel.get('parser', 'auto'))
            if (signal['parsed'].get('message_role') in ('confirmation', 'commentary')
                    or (current_meaning.get('message_role') in ('confirmation', 'commentary') and current_meaning['action'] == 'ignore')):
                raise ValueError('此消息为原计划确认或行情叙述，只展示说明，不能转为交易指令')
            if mode == 'live' and signal.get('origin') == 'telegram_web':
                raise ValueError('网页版采集目前仅支持模拟跟单，不能提交实盘订单')
            if settings['paused'] or not settings[mode + '_enabled']:
                raise ValueError('跟单已暂停或当前运行方式未启用')
            if signal['historical'] or time.time() - signal['message_time'] > settings['signal_ttl_seconds']:
                raise ValueError('信号已过期，禁止补开旧单；请等待新消息')
            receipt_id = stable_id('receipt', user_id, signal_id, mode)
            if self.store.get(db, user_id, receipt_id):
                return signal
            parsed = validate_plan(approved) if approved is not None else signal['parsed']
            if approved is None and (signal['status'] not in ('ready', 'executed') or parsed.get('requires_review')):
                raise ValueError('请先确认待审查信号的参数')
            if parsed['action'] in ('ignore', 'snapshot'):
                raise ValueError('观察消息不支持下单')
            parsed = validate_plan(parsed)
            symbol = parsed.get('symbol')
        quote = self.market.quote(symbol) if symbol else None
        if mode == 'live':
            from .live import execute_live
            return execute_live(self, user_id, signal_id, parsed, quote)
        with self.store.tx() as db:
            # 获取行情期间配置、信号或其他请求可能发生变化，必须再次核验。
            current = self.store.get(db, user_id, signal_id)
            settings = self.store.settings(db, user_id)
            if current['updated_at'] != signal['updated_at']:
                raise ValueError('消息已变化，请刷新后重新确认')
            if settings['paused'] or not settings['paper_enabled']:
                raise ValueError('模拟跟单已暂停')
            if time.time() - signal['message_time'] > settings['signal_ttl_seconds']:
                raise ValueError('信号已过期')
            if self.store.get(db, user_id, receipt_id):
                return current
            wallet = self.wallet(db, user_id, signal['source_id'], mode, settings)
            positions = self.store.list(db, user_id, 'position', signal['source_id'], mode, 'open')
            matches = [p for p in positions if p['symbol'] == symbol and
                       (not parsed.get('side') or p['side'] == parsed['side'])]
            action = parsed['action']
            if action in ('open', 'add'):
                for leg in parsed['legs']:
                    if leg['kind'] == 'market' and leg.get('price') and abs(quote['last'] / leg['price'] - 1) * 100 > settings['max_slippage_pct']:
                        signal.update(status='review', reason='当前价格偏离频道参考价，已阻止追价')
                        return self.store.put(db, user_id, 'signal', signal)
            if action in ('add', 'reduce', 'close', 'update') and len(matches) != 1:
                signal.update(status='review', reason='没有唯一的本频道对应持仓；不能把加仓或减仓猜成新开仓')
                return self.store.put(db, user_id, 'signal', signal)
            if parsed.get('cancel_pending') or action == 'cancel':
                for order in self.store.list(db, user_id, 'order', signal['source_id'], mode, 'pending'):
                    if not symbol or order['symbol'] == symbol:
                        order['status'] = 'cancelled'
                        self.store.put(db, user_id, 'order', order)
            if action == 'update':
                position = matches[0]
                if parsed.get('move_breakeven'):
                    position['stop_loss'] = position['average']
                elif parsed.get('stop_loss'):
                    position['stop_loss'] = parsed['stop_loss']
                else:
                    raise ValueError('缺少明确的新止损价格')
                self.store.put(db, user_id, 'position', position)
            elif action in ('reduce', 'close'):
                position = matches[0]
                self._close(db, user_id, wallet, position, quote,
                            1 if action == 'close' else parsed['fraction'], settings, signal_id, 'channel')
            elif action in ('open', 'add'):
                if action == 'open' and matches:
                    signal.update(status='review', reason='本频道已有同方向持仓，请确认是否属于加仓')
                    return self.store.put(db, user_id, 'signal', signal)
                for index, leg in enumerate(parsed['legs']):
                    order_id = stable_id('order', user_id, signal_id, mode, index)
                    if self.store.get(db, user_id, order_id):
                        continue
                    position = matches[0] if matches else None
                    reference = leg.get('price')
                    if leg['kind'] == 'market' and reference and abs(quote['last'] / reference - 1) * 100 > settings['max_slippage_pct']:
                        signal.update(status='review', reason='当前价格偏离频道参考价，已阻止追价')
                        return self.store.put(db, user_id, 'signal', signal)
                    order = {'id': order_id, 'source_id': signal['source_id'], 'mode': mode,
                             'signal_id': signal_id, 'symbol': symbol, 'side': parsed['side'],
                             'action': action, 'kind': leg['kind'], 'price': reference,
                             'margin_pct': min(leg.get('margin_pct') or settings['margin_pct'], settings['margin_pct']),
                             'leverage': min(leg.get('leverage') or settings['max_leverage'], settings['max_leverage']),
                             'add_fraction': parsed.get('fraction', 1), 'position_id': (position or {}).get('id'),
                             'stop_loss': parsed.get('stop_loss'), 'take_profits': parsed.get('take_profits', []),
                             'status': 'pending', 'expires_at': time.time() + settings['pending_ttl_seconds']}
                    self.store.put(db, user_id, 'order', order)
                    self._fill_open(db, user_id, wallet, order, quote, settings)
            self.store.put(db, user_id, 'receipt', {'id': receipt_id, 'source_id': signal['source_id'], 'mode': mode})
            signal.update(status='executed', reason='模拟指令已处理；限价单等待真实价格触发', approved_plan=parsed)
            return self.store.put(db, user_id, 'signal', signal)

    def _fill_open(self, db, user_id, wallet, order, quote, settings):
        """以买一卖一撮合并扣除手续费、滑点及占用保证金。"""
        buy = order['side'] == 'long'
        top = quote['ask'] if buy else quote['bid']
        if order['kind'] == 'limit' and ((buy and top > order['price']) or (not buy and top < order['price'])):
            return
        price = top * (1 + settings['slippage'] * (1 if buy else -1))
        if order['kind'] == 'limit':
            price = min(price, order['price']) if buy else max(price, order['price'])
        positions = self.store.list(db, user_id, 'position', order['source_id'], 'paper', 'open')
        existing = [p for p in positions if p['symbol'] == order['symbol'] and p['side'] == order['side']]
        position = existing[0] if existing else None
        # 一个信号内多个分批入场可归于同一持仓；独立信号必须走加仓语义。
        leverage = position['leverage'] if position else order['leverage']
        equity = wallet['cash'] + sum(p['margin'] + p.get('unrealized_pnl', 0) for p in positions)
        if order['action'] == 'add':
            if not position or position['id'] != order['position_id']:
                order.update(status='rejected', reason='原持仓已关闭，旧加仓指令失效')
                self.store.put(db, user_id, 'order', order)
                return
            quantity = position['quantity'] * order['add_fraction']
        else:
            quantity = max(0, equity) * order['margin_pct'] / 100 * leverage / price
        quantum = quote['quantum']
        quantity = math.floor((quantity + 1e-12) / quantum) * quantum
        margin, fee = quantity * price / leverage, quantity * price * settings['fee_rate']
        used = sum(p['margin'] for p in positions)
        if quantity < quote['minimum'] or margin + fee > wallet['cash'] or used + margin > max(0, equity) * settings['max_exposure_pct'] / 100:
            order.update(status='rejected', reason='最小数量、可用资金或最大保证金占用限制')
            self.store.put(db, user_id, 'order', order)
            return
        stop = order.get('stop_loss') or price * (1 - settings['default_stop_pct'] / 100 * (1 if buy else -1))
        if (buy and stop >= price) or (not buy and stop <= price):
            order.update(status='rejected', reason='止损方向与成交价不匹配')
            self.store.put(db, user_id, 'order', order)
            return
        if position is None:
            pid = stable_id('position', order['id'])
            position = {'id': pid, 'cycle_id': stable_id('cycle', pid), 'source_id': order['source_id'], 'mode': 'paper',
                        'symbol': order['symbol'], 'side': order['side'], 'quantity': 0.0,
                        'average': 0.0, 'margin': 0.0, 'leverage': leverage, 'realized_pnl': 0.0,
                        'fees': 0.0, 'status': 'open', 'opened_at': time.time(),
                        'stop_loss': stop, 'take_profits': order.get('take_profits', []), 'tp_done': []}
        total = position['quantity'] + quantity
        position.update(average=(position['quantity'] * position['average'] + quantity * price) / total,
                        quantity=total, margin=position['margin'] + margin, fees=position['fees'] + fee,
                        unrealized_pnl=0.0, mark_price=quote['last'], quote_time=quote['timestamp'])
        wallet['cash'] -= margin + fee
        wallet['fees'] += fee
        wallet['realized_pnl'] -= fee
        position['realized_pnl'] -= fee
        order.update(status='filled', quantity=quantity, fill_price=price, fee=fee, filled_at=time.time(),
                     effective_leverage=leverage, position_id=position['id'])
        for kind, item in [('order', order), ('position', position), ('wallet', wallet)]:
            self.store.put(db, user_id, kind, item)

    def _close(self, db, user_id, wallet, position, quote, fraction, settings, signal_id, reason):
        """部分平仓记成交，完全平仓时才结算一个胜率样本。"""
        fraction = finite(fraction, '平仓比例', .000001, 1)
        quantity = position['quantity'] if fraction >= 1 else math.floor(
            (position['quantity'] * fraction + 1e-12) / quote['quantum']) * quote['quantum']
        if quantity < quote['minimum'] and fraction < 1:
            raise ValueError('部分平仓数量低于合约最小下单量')
        buy_to_close = position['side'] == 'short'
        price = (quote['ask'] if buy_to_close else quote['bid']) * (1 + settings['slippage'] * (1 if buy_to_close else -1))
        pnl = quantity * (price - position['average']) * (1 if position['side'] == 'long' else -1)
        fee = quantity * price * settings['fee_rate']
        released = position['margin'] * quantity / position['quantity']
        wallet['cash'] += released + pnl - fee
        wallet['realized_pnl'] += pnl - fee
        wallet['fees'] += fee
        position['quantity'] -= quantity
        position['margin'] -= released
        position['fees'] += fee
        position['realized_pnl'] += pnl - fee
        position['last_price'] = price
        fill = {'source_id': position['source_id'], 'mode': position['mode'], 'position_id': position['id'],
                'symbol': position['symbol'], 'side': position['side'], 'quantity': quantity,
                'entry_price': position['average'], 'price': price, 'gross_pnl': pnl,
                'fee': fee, 'net_pnl': pnl - fee, 'reason': reason, 'signal_id': signal_id,
                'closed_at': time.time(), 'status': 'filled'}
        self.store.put(db, user_id, 'fill', fill)
        if position['quantity'] < quote['quantum'] * .5:
            position.update(quantity=0, margin=0, status='closed', closed_at=time.time(), unrealized_pnl=0)
            self.store.put(db, user_id, 'cycle', {
                'id': position['cycle_id'], 'source_id': position['source_id'], 'mode': position['mode'],
                'symbol': position['symbol'], 'side': position['side'], 'net_pnl': position['realized_pnl'],
                'fees': position['fees'], 'opened_at': position['opened_at'], 'closed_at': position['closed_at'],
                'status': 'closed', 'outcome': 'win' if position['realized_pnl'] > 1e-8 else
                'loss' if position['realized_pnl'] < -1e-8 else 'flat'})
            for pending in self.store.list(db, user_id, 'order', position['source_id'], position['mode'], 'pending'):
                if pending['symbol'] == position['symbol']:
                    pending.update(status='cancelled', reason='对应持仓完全关闭，关联挂单自动撤销')
                    self.store.put(db, user_id, 'order', pending)
        self.store.put(db, user_id, 'wallet', wallet)
        self.store.put(db, user_id, 'position', position)
        return fill

    def tick(self):
        """使用新鲜行情处理模拟挂单和止损止盈；服务重启后从账本恢复。"""
        with self.store.tx() as db:
            users = [r[0] for r in db.execute('SELECT DISTINCT user_id FROM ft_objects')]
        for user_id in users:
            with self.store.tx() as db:
                orders = self.store.list(db, user_id, 'order', mode='paper', status='pending')
                positions = self.store.list(db, user_id, 'position', mode='paper', status='open')
            symbols = {x['symbol'] for x in orders + positions}
            for symbol in symbols:
                try:
                    quote = self.market.quote(symbol)
                    with self.store.tx() as db:
                        settings = self.store.settings(db, user_id)
                        for old in [o for o in orders if o['symbol'] == symbol]:
                            order = self.store.get(db, user_id, old['id'])
                            if order['status'] != 'pending':
                                continue
                            if time.time() > order['expires_at']:
                                order.update(status='expired', reason='挂单有效期已结束')
                                self.store.put(db, user_id, 'order', order)
                            elif not settings['paused'] and settings['paper_enabled']:
                                wallet = self.wallet(db, user_id, order['source_id'], 'paper', settings)
                                self._fill_open(db, user_id, wallet, order, quote, settings)
                        for position in self.store.list(db, user_id, 'position', mode='paper', status='open'):
                            if position['symbol'] != symbol:
                                continue
                            position.update(mark_price=quote['last'], quote_time=quote['timestamp'],
                                            unrealized_pnl=position['quantity'] * (quote['last'] - position['average']) *
                                            (1 if position['side'] == 'long' else -1), quote_error='')
                            wallet = self.wallet(db, user_id, position['source_id'], 'paper', settings)
                            # 暂停阻止新单，已有仓位的保护性止损继续生效。
                            price = quote['bid'] if position['side'] == 'long' else quote['ask']
                            stop_hit = price <= position['stop_loss'] if position['side'] == 'long' else price >= position['stop_loss']
                            if stop_hit or position['margin'] + position['unrealized_pnl'] <= 0:
                                self._close(db, user_id, wallet, position, quote, 1, settings, '',
                                            'stop_loss' if stop_hit else 'margin_exhausted')
                                continue
                            for index, target in enumerate(position['take_profits']):
                                hit = price >= target['price'] if position['side'] == 'long' else price <= target['price']
                                if hit and index not in position['tp_done']:
                                    self._close(db, user_id, wallet, position, quote, target['fraction'], settings, '', 'take_profit')
                                    position['tp_done'].append(index)
                                    if position['status'] == 'closed':
                                        break
                            self.store.put(db, user_id, 'position', position)
                except Exception as exc:
                    self.last_error = '行情或模拟处理失败：' + type(exc).__name__
                    with self.store.tx() as db:
                        for position in self.store.list(db, user_id, 'position', mode='paper', status='open'):
                            if position['symbol'] == symbol:
                                position['quote_error'] = '行情不可用或过期，未使用旧价成交'
                                self.store.put(db, user_id, 'position', position)
        self.last_tick = time.time()

    def close_position(self, user_id, position_id, fraction=1):
        """用户手动平仓，只操作当前用户的已开持仓。"""
        with self.store.tx() as db:
            position = self.store.get(db, user_id, position_id)
            if not position or position.get('status') != 'open' or 'quantity' not in position:
                raise ValueError('持仓不存在或已关闭')
        quote = self.market.quote(position['symbol'])
        if position['mode'] == 'live':
            from .live import close_live_position
            return close_live_position(self, user_id, position_id, quote, fraction)
        with self.store.tx() as db:
            position = self.store.get(db, user_id, position_id)
            if position['status'] != 'open':
                raise ValueError('持仓已关闭，请刷新')
            settings = self.store.settings(db, user_id)
            wallet = self.wallet(db, user_id, position['source_id'], 'paper', settings)
            return self._close(db, user_id, wallet, position, quote, fraction, settings, '', 'manual')

    def state(self, user_id, period='day', mode='paper'):
        """展示来源隔离的状态及按平仓时间归属的日/周/月净胜率。"""
        if period not in ('day', 'week', 'month') or mode not in ('paper', 'live'):
            raise ValueError('统计周期或方式无效')
        with self.store.tx() as db:
            self.store.ensure_user(db, user_id)
            settings = self.store.settings(db, user_id)
            result = {'settings': settings, 'channels': self.store.list(db, user_id, 'channel'),
                      'signals': self.store.list(db, user_id, 'signal', limit=200),
                      'orders': self.store.list(db, user_id, 'order', mode=mode, limit=200),
                      'positions': self.store.list(db, user_id, 'position', mode=mode, status='open'),
                      'wallets': self.store.list(db, user_id, 'wallet', mode=mode),
                      'fills': self.store.list(db, user_id, 'fill', mode=mode, limit=200)}
            cycles = self.store.list(db, user_id, 'cycle', mode=mode, limit=100000)
        # 历史消息仅提供最新解析预览，不改原账本、确认计划或触发补单。@author wuyc
        from .parser import PARSER_VERSION
        channels = {c['id']: c for c in result['channels']}
        result['channels'].sort(key=lambda c: (0 if '三马' in c['title'] or c['id'].endswith(':sanma') else 1))
        earlier = defaultdict(list)
        for signal in sorted(result['signals'], key=signal_order):
            if ((signal['status'] == 'historical' or (channels.get(signal['source_id'], {}).get('parser') == 'sanma' and signal['status'] != 'executed')) and not signal.get('approved_plan')
                    and signal.get('parsed', {}).get('version', 1) < PARSER_VERSION):
                channel = channels.get(signal['source_id'], {})
                signal['parsed_preview'] = parse_message(signal['text'], channel.get('parser', 'auto'))
            preview = signal.get('parsed_preview', signal['parsed'])
            link_sanma_context(preview, earlier[signal['source_id']], signal['message_time'], signal.get('reply_to'))
            earlier[signal['source_id']].append({**signal, 'parsed': preview})
        zone = ZoneInfo(settings['stats_timezone'])
        rows = defaultdict(lambda: {'closed': 0, 'wins': 0, 'losses': 0, 'flat': 0, 'net_pnl': 0.0,
                                    'profit_pnl': 0.0, 'loss_pnl': 0.0, 'fees': 0.0})
        for cycle in cycles:
            dt = datetime.fromtimestamp(cycle['closed_at'], zone)
            bucket = dt.strftime('%Y-%m-%d') if period == 'day' else dt.strftime('%Y-%m') if period == 'month' else \
                (dt.date() - timedelta(days=dt.weekday())).isoformat()
            row = rows[(cycle['source_id'], bucket)]
            row['closed'] += 1
            row[{'win': 'wins', 'loss': 'losses', 'flat': 'flat'}[cycle['outcome']]] += 1
            row['net_pnl'] += cycle['net_pnl']
            # 分开累计净盈利及净亏损，手续费后亏损也计入败单。@author wuyc
            row['profit_pnl'] += max(0, cycle['net_pnl'])
            row['loss_pnl'] += min(0, cycle['net_pnl'])
            row['fees'] += cycle['fees']
        result['statistics'] = [{'source_id': key[0], 'period': key[1], **value,
                                 'win_rate': value['wins'] / value['closed'] * 100}
                                for key, value in sorted(rows.items(), key=lambda x: x[0][1], reverse=True)]
        for wallet in result['wallets']:
            positions = [p for p in result['positions'] if p['source_id'] == wallet['source_id']]
            wallet['used_margin'] = sum(p['margin'] for p in positions)
            wallet['unrealized_pnl'] = sum(p.get('unrealized_pnl', 0) for p in positions)
            wallet['equity'] = wallet['cash'] + wallet['used_margin'] + wallet['unrealized_pnl']
        result.update(worker={'last_tick': self.last_tick, 'last_error': self.last_error}, mode=mode, period=period)
        return result


def validate_plan(plan):
    """人工修订也只允许有限字段与数值，不能注入代码或自由请求地址。"""
    if not isinstance(plan, dict):
        raise ValueError('计划必须为JSON对象')
    action = plan.get('action')
    if action not in ('open', 'add', 'reduce', 'close', 'cancel', 'update'):
        raise ValueError('不支持的跟单动作')
    symbol = str(plan.get('symbol') or '')
    import re
    if action != 'cancel' and not re.fullmatch(r'[A-Z0-9]{2,12}-USDT-SWAP', symbol):
        raise ValueError('合约格式示例：BTC-USDT-SWAP')
    side = plan.get('side')
    if action in ('open', 'add') and side not in ('long', 'short'):
        raise ValueError('请选择long或short方向')
    out = {'action': action, 'symbol': symbol or None, 'side': side,
           'fraction': finite(plan.get('fraction', 1), '仓位比例', .000001, 100 if action == 'add' else 1),
           'cancel_pending': bool(plan.get('cancel_pending')), 'move_breakeven': bool(plan.get('move_breakeven')),
           'stop_loss': finite(plan['stop_loss'], '止损价', .000000001) if plan.get('stop_loss') else None,
           'legs': [], 'take_profits': [], 'requires_review': False}
    if action in ('open', 'add'):
        if not isinstance(plan.get('legs'), list) or not 1 <= len(plan['legs']) <= 5:
            raise ValueError('入场计划需要1至5档')
        for leg in plan['legs']:
            if leg.get('kind') not in ('market', 'limit'):
                raise ValueError('订单类型只能为market或limit')
            price = finite(leg['price'], '入场参考价', .000000001) if leg.get('price') else None
            if leg['kind'] == 'limit' and not price:
                raise ValueError('限价单必须填写价格')
            out['legs'].append({'kind': leg['kind'], 'price': price,
                                'margin_pct': finite(leg['margin_pct'], '保证金比例', .01, 30) if leg.get('margin_pct') else None,
                                'leverage': finite(leg['leverage'], '杠杆', 1, 125) if leg.get('leverage') else None})
    if not isinstance(plan.get('take_profits', []), list) or len(plan.get('take_profits', [])) > 6:
        raise ValueError('止盈档位最多6档')
    for target in plan.get('take_profits', []):
        out['take_profits'].append({'price': finite(target['price'], '止盈价', .000000001),
                                    'fraction': finite(target.get('fraction'), '每档按剩余持仓平仓比例', .000001, 1)})
    return out
