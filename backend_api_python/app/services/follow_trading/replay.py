"""历史消息独立回放；不会调用实时模拟或实盘下单接口。 @author wuyc"""
from copy import deepcopy
import json
import math
import re
import threading
import time
import uuid

from .history import HistoryMarket
from .parser import parse_message, link_sanma_context, same_sanma_plan, signal_order


def minute_after(timestamp):
    """下一完整分钟才开始响应消息，避免偷看发送前的最高最低价。 @author wuyc"""
    return (int(timestamp)//60+1)*60


def replay_plan(signal, parser, policy):
    """仅为回放解释明确文字；多解和编辑后的消息保持排除。 @author wuyc"""
    text = signal['text']
    if signal.get('revisions') or '编辑' in signal.get('reason', ''):
        raise ValueError('消息曾编辑，缺少可验证的原始版本时间，不参与历史回放')
    normalized = re.sub(r'】\s*[：:]', '】', text)
    # 实盘监控的新格式明确区分“开新仓”与下方快照，仅用于历史解析。 @author wuyc
    if parser in ('auto', 'aoying') and re.search(r'【币种】|【原仓位】|【开仓量】', normalized):
        normalized = re.sub(r'[^\n]*开新仓了', '开仓：', normalized)
        normalized = re.sub(r'[^\n]*加仓了', '加仓：', normalized)
        normalized = re.sub(r'[^\n]*减仓了', '减仓：', normalized)
        normalized = re.sub(r'([加减开平])仓\s*·', r'\1仓：', normalized)
        old = re.search(r'【原仓位】\s*([\d,.]+)', normalized)
        new = re.search(r'【现仓位】\s*([\d,.]+)', normalized)
        if old and new and not re.search(r'【(?:加仓量|减仓量)】', normalized):
            change = abs(float(old.group(1).replace(',',''))-float(new.group(1).replace(',','')))
            normalized = '【'+('加仓量' if float(new.group(1).replace(',','')) > float(old.group(1).replace(',','')) else '减仓量')+'】'+str(change)+'\n'+normalized
        plan = parse_message(normalized, 'aoying')
    else:
        normalized = re.sub(r'(\d[\d,.]*)附近市价格?直接[空多]', r'市价进场 \1', text)
        plan = parse_message(normalized, parser)
    if not plan.get('message_role') and plan['action'] in ('open', 'add', 'reduce', 'close', 'update') and re.search(r'昨天|曾经|当时|回顾', text):
        raise ValueError('包含历史战绩回顾，不能当作当时的新开平仓指令')
    reasons, assumptions = list(plan.get('review_reasons', [])), []
    targets = plan.get('take_profits', [])
    if targets:
        explicit = re.search(r'止盈\s*(\d+(?:\.\d+)?)%\s*(?:移动保本|仓位|持仓)', text)
        fraction = float(explicit.group(1))/100 if explicit else None
        if len(targets) == 1 and fraction is not None:
            targets[0]['fraction'] = fraction
        elif len(targets) == 2 and fraction is not None:
            targets[0]['fraction'], targets[1]['fraction'] = fraction, 1.0
            assumptions.append('首档按原文比例，末档平掉剩余仓位')
        elif policy == 'equal':
            for i, target in enumerate(targets):
                target['fraction'] = 1/(len(targets)-i)
            assumptions.append('未明确止盈比例按原始仓位等份分配（假设情景）')
        if all(t.get('fraction') and 0 < t['fraction'] <= 1 for t in targets):
            reasons = [r for r in reasons if '多档止盈' not in r]
    conditional = re.search(r'二选一|两个都做|或者|或\s*\d|可以提高|提前|一半', text)
    if conditional and plan['action'] not in ('ignore', 'snapshot'):
        reasons.append('存在替代方案或条件指令，历史回放需明确唯一参数')
    if not conditional and ('睡觉挂' in text or '移动保本' in text):
        reasons = [r for r in reasons if '条件、替代' not in r]
        if '移动保本' in text and targets:
            plan['breakeven_after_tp'] = True
            assumptions.append('首档止盈后将剩余仓位止损移到成交均价')
    if reasons and plan['action'] not in ('ignore', 'snapshot'):
        raise ValueError('；'.join(reasons))
    plan['assumptions'] = assumptions
    return plan


class ReplaySimulation:
    """每位老师一个独立资金账户，逐分钟按时间顺序处理消息和订单。 @author wuyc"""

    def __init__(self, settings, start, end):
        self.settings, self.start, self.end = settings, start, end
        self.initial = float(settings['initial_balance'])
        self.cash = self.initial
        self.positions, self.pending, self.cycles, self.messages = {}, [], [], {}
        self.bars, self.instruments = {}, {}

    def run(self, signals, parser, policy, history):
        """完整行情校验成功后才执行该标的；不补造缺少的头仓。 @author wuyc"""
        events, symbols, earlier = {}, set(), []
        for signal in sorted(signals, key=signal_order):
            row = {'signal_id': signal['id'], 'message_time': signal['message_time'], 'status': 'observed', 'reason': '', 'cycle_ids': []}
            self.messages[signal['id']] = row
            try:
                plan = replay_plan(signal, parser, policy)
                link_sanma_context(plan, earlier, signal['message_time'], signal.get('reply_to'))
                earlier.append({**signal, 'parsed': plan})
                row['message_role'] = plan.get('message_role')
                row['context_signal_id'] = plan.get('context_signal_id')
                row['context_message_time'] = plan.get('context_message_time')
                row['action'], row['symbol'], row['assumptions'] = plan['action'], plan.get('symbol'), plan.get('assumptions', [])
                if plan['action'] in ('ignore', 'snapshot'):
                    row['reason'] = plan['summary'] if plan.get('message_role') else '资讯或快照，没有独立开仓指令'
                    continue
                if not plan.get('symbol') and plan['action'] != 'cancel':
                    raise ValueError('缺少明确交易标的，不跨标的猜测')
                ts = minute_after(signal['message_time'])
                if ts >= self.end:
                    row.update(status='waiting', reason='等待消息后的完整分钟收盘')
                    continue
                if plan.get('symbol'):
                    symbols.add(plan['symbol'])
                events.setdefault(ts, []).append((signal['id'], plan))
            except ValueError as exc:
                row.update(status='excluded', reason=str(exc))
        if len(symbols) > 8:
            raise ValueError('单次最多回放8个标的，请缩短日期范围')
        errors = {}
        for symbol in sorted(symbols):
            try:
                first = min(ts for ts, actions in events.items() if any(p.get('symbol') == symbol for _, p in actions))
                self.instruments[symbol] = history.market.instrument(symbol)
                self.bars[symbol] = {r[0]: r for r in history.candles(symbol, first, self.end)}
            except Exception as exc:
                errors[symbol] = str(exc) if isinstance(exc, ValueError) else 'OKX 历史行情请求失败，可稍后重试'
        for ts in range(self.start, self.end, 60):
            # 先处理本分钟开始时已知的消息，再处理本分钟价格；不读取后续消息。 @author wuyc
            for sid, plan in events.get(ts, []):
                if plan.get('symbol') in errors:
                    self.messages[sid].update(status='excluded', reason=errors[plan['symbol']])
                else:
                    self._event(sid, plan, ts)
            for symbol, bars in self.bars.items():
                if ts in bars:
                    self._tick(symbol, bars[ts])
        for order in self.pending:
            if order['status'] == 'pending':
                self.messages[order['sid']]['reason'] = '仍有未成交挂单，未计入已平仓胜率'
        for row in self.messages.values():
            orders = [o for o in self.pending if o['sid'] == row['signal_id']]
            row['entry_legs'] = [{'kind':o['leg']['kind'], 'price':o['leg'].get('price'), 'status':o['status'],
                                  'fill_price':o.get('fill_price'), 'filled_at':o.get('filled_at')} for o in orders]
            if orders and all(o['status'] in ('expired','cancelled') for o in orders):
                row.update(status='unfilled', reason='入场挂单已到期或撤销，没有成交，不计入胜率')
        for pos in self.positions.values():
            candle = self.bars[pos['symbol']][self.end-60]
            pos['mark_price'], pos['unrealized_pnl'] = candle[4], (candle[4]-pos['average'])*pos['quantity']*pos['direction']
        closed = self.cycles
        wins, losses = sum(p['net_pnl'] > 1e-8 for p in closed), sum(p['net_pnl'] < -1e-8 for p in closed)
        return {'settings': self.settings, 'start': self.start, 'end': self.end,
                'messages': list(self.messages.values()), 'cycles': closed, 'positions': list(self.positions.values()),
                'summary': {'initial_balance': self.initial, 'closed': len(closed), 'wins': wins, 'losses': losses,
                            'flat': len(closed)-wins-losses, 'win_rate': wins/len(closed)*100 if closed else None,
                            'net_pnl': sum(p['net_pnl'] for p in closed), 'fees': sum(p['fees'] for p in closed),
                            'open': len(self.positions), 'unrealized_pnl': sum(p['unrealized_pnl'] for p in self.positions.values()),
                            'pending': sum(o['status'] == 'pending' for o in self.pending),
                            'excluded': sum(r['status'] == 'excluded' for r in self.messages.values()),
                            'equity': self.cash+sum(p['margin']+p['unrealized_pnl'] for p in self.positions.values())},
                'coverage': {'messages': len(signals), 'from': min((s['message_time'] for s in signals), default=None),
                             'to': max((s['message_time'] for s in signals), default=None), 'market_errors': errors}}

    def _event(self, sid, plan, ts):
        """把消息挂到该老师、该标的的仓位，缺少匹配头仓时不执行加减仓。 @author wuyc"""
        row, symbol = self.messages[sid], plan.get('symbol')
        pos = self.positions.get(symbol)
        if plan.get('cancel_pending') or plan['action'] == 'cancel':
            for order in self.pending:
                if order['status'] == 'pending' and (not symbol or order['symbol'] == symbol):
                    order['status'] = 'cancelled'
            row.update(status='applied', reason='已撤销该老师对应回放挂单')
        if plan['action'] in ('open', 'add'):
            if plan['action'] == 'open' and any(o['symbol'] == symbol and o['status'] == 'pending' for o in self.pending):
                existing = next((o for o in self.pending if o['symbol'] == symbol and o['status'] == 'pending' and same_sanma_plan(plan, o['plan'])), None)
                if plan.get('message_role') and existing:
                    row.update(status='observed', message_role='confirmation', context_signal_id=existing['sid'],
                               context_message_time=self.messages[existing['sid']]['message_time'],
                               reason='重复确认相同的在途计划，保留原入场与保护条件，不生成额外挂单')
                    return
                row.update(status='excluded', reason='已有未成交入场计划，需明确撤单后才能建立新计划')
                return
            if pos and plan['action'] == 'open':
                row.update(status='excluded', reason='该标的仍有未平头仓，重复开仓消息不能自动解释为加仓')
                return
            if pos and pos['side'] != plan['side']:
                row.update(status='excluded', reason='存在相反方向未平仓头寸，需明确先平仓')
                return
            if plan['action'] == 'add' and not pos:
                row.update(status='excluded', reason='缺少此前开仓消息，无法回放加仓')
                return
            if not plan['legs']:
                row.update(status='excluded', reason='缺少明确入场档位')
                return
            for leg in plan['legs']:
                self.pending.append({'sid': sid, 'symbol': symbol, 'plan': deepcopy(plan), 'leg': leg, 'at': ts, 'status': 'pending'})
            row.update(status='pending', reason=f"已创建{len(plan['legs'])}个独立入场档位")
        elif plan['action'] in ('close', 'reduce', 'update'):
            if plan['action'] == 'close':
                for order in self.pending:
                    if order['symbol'] == symbol and order['status'] == 'pending':
                        order['status'] = 'cancelled'
            if not pos or (plan.get('side') and pos['side'] != plan['side']):
                row.update(status='excluded', reason='缺少匹配的已成交开仓记录，不推断历史持仓')
                return
            row['cycle_ids'].append(pos['id'])
            if plan['action'] == 'update':
                stop = pos['average'] if plan.get('move_breakeven') else plan.get('stop_loss')
                if stop:
                    pos['stop_loss'] = stop
                row.update(status='applied', reason='已更新回放持仓的保护止损')
            else:
                bar = self.bars[symbol][ts]
                self._close(pos, plan['fraction'] if plan['action'] == 'reduce' else 1, bar[1], ts, '老师消息平仓', sid)
                row.update(status='applied', reason='按消息后的下一完整分钟开盘价模拟平仓')

    def _fill(self, order, bar):
        """逐档检查余额、保证金和最小数量，成交后共享止盈止损。 @author wuyc"""
        sid, symbol, plan, leg = order['sid'], order['symbol'], order['plan'], order['leg']
        ts, o, h, l, _ = bar
        if ts-order['at'] >= self.settings['pending_ttl_seconds']:
            order['status'] = 'expired'
            self.messages[sid]['reason'] = '挂单到期未成交'
            return
        direction = -1 if plan['side'] == 'short' else 1
        limit = leg.get('price') if leg['kind'] == 'limit' else None
        if limit and not (l <= limit if direction == 1 else h >= limit):
            return
        raw = (min(o, limit) if direction == 1 else max(o, limit)) if limit else o
        price = raw*(1+direction*self.settings['slippage'])
        if limit:
            price = min(price, limit) if direction == 1 else max(price, limit)
        pos = self.positions.get(symbol)
        if plan['action'] == 'add' and not pos:
            order['status'] = 'rejected'
            return
        leverage = pos['leverage'] if pos else min(leg.get('leverage') or self.settings['max_leverage'], self.settings['max_leverage'])
        equity = self.cash+sum(p['margin']+(self.bars[s][ts][1]-p['average'])*p['quantity']*p['direction'] for s,p in self.positions.items())
        margin_pct = min(leg.get('margin_pct') or self.settings['margin_pct'], self.settings['margin_pct'])
        amount = pos['quantity']*plan['fraction'] if plan['action'] == 'add' else equity*margin_pct/100*leverage/price
        quantum = self.instruments[symbol]['quantum']
        amount = math.floor(amount/quantum+1e-9)*quantum
        margin, fee = amount*price/leverage, amount*price*self.settings['fee_rate']
        stop = plan.get('stop_loss') or price*(1-direction*self.settings['default_stop_pct']/100)
        targets = plan.get('take_profits', [])
        reason = None
        if amount < self.instruments[symbol]['minimum'] or self.cash < margin+fee or equity <= 0:
            reason = '资金不足或数量小于OKX合约最小数量'
        elif not limit and leg.get('price') and abs(price/leg['price']-1)*100 > self.settings['max_slippage_pct']:
            reason = '发送后的OKX价格偏离消息参考价，超过配置的允许偏差'
        elif sum(p['margin'] for p in self.positions.values())+margin > equity*self.settings['max_exposure_pct']/100+1e-8:
            reason = '保证金超过配置的总占用上限'
        elif (price-stop)*direction <= 0 or any((t['price']-price)*direction <= 0 for t in targets):
            reason = '止损或止盈方向与实际成交价冲突，不猜测执行'
        if reason:
            order['status'] = 'rejected'
            self.messages[sid].update(status='excluded', reason=reason)
            return
        if not pos:
            pos = {'id': uuid.uuid4().hex, 'symbol': symbol, 'side': plan['side'], 'direction': direction,
                   'quantity': 0., 'average': 0., 'margin': 0., 'fees': 0., 'net_pnl': 0., 'leverage': leverage,
                   'opened_at': ts, 'signal_ids': [], 'fills': [], 'assumptions': [], 'ambiguous_bars': 0}
            self.positions[symbol] = pos
        pos['average'] = (pos['average']*pos['quantity']+price*amount)/(pos['quantity']+amount)
        pos['quantity'] += amount
        pos['margin'] += margin
        pos['fees'] += fee
        pos['net_pnl'] -= fee
        pos['stop_loss'] = (max(pos['stop_loss'], stop) if direction == 1 else min(pos['stop_loss'], stop)) if pos.get('stop_loss') else stop
        # 第二档入场不能重置已触发的止盈状态。 @author wuyc
        if not pos.get('take_profits'):
            pos['take_profits'] = deepcopy(targets)
        pos['breakeven_after_tp'] = pos.get('breakeven_after_tp', False) or plan.get('breakeven_after_tp', False)
        pos['assumptions'] = list(dict.fromkeys(pos['assumptions']+plan.get('assumptions', [])))
        if not plan.get('stop_loss'):
            pos['assumptions'] = list(dict.fromkeys(pos['assumptions']+['原文未给止损，使用配置的默认保护止损']))
        if sid not in pos['signal_ids']:
            pos['signal_ids'].append(sid)
        pos['fills'].append({'time': ts, 'action': 'open', 'price': price, 'quantity': amount, 'fee': fee, 'signal_id': sid})
        if limit and (o > limit if direction == 1 else o < limit):
            pos['defer_tp_until'] = ts+60
            pos['assumptions'] = list(dict.fromkeys(pos['assumptions']+['分钟内限价触及成交，最早下一分钟才计算止盈；本分钟仍执行保护止损']))
        self.cash -= margin+fee
        order['status'] = 'filled'
        order['fill_price'], order['filled_at'] = price, ts
        row = self.messages[sid]
        row.update(status='filled', reason='按OKX历史分钟行情模拟成交，费用和滑点已计入')
        if pos['id'] not in row['cycle_ids']:
            row['cycle_ids'].append(pos['id'])

    def _close(self, pos, fraction, raw, ts, reason, sid=None):
        """部分平仓只累加本周期，全部平仓后才生成一笔胜率样本。 @author wuyc"""
        amount = pos['quantity'] if fraction >= 1 else math.floor(pos['quantity']*fraction/self.instruments[pos['symbol']]['quantum']+1e-9)*self.instruments[pos['symbol']]['quantum']
        if amount <= 0:
            return
        price = raw*(1-pos['direction']*self.settings['slippage'])
        fee = amount*price*self.settings['fee_rate']
        gross = (price-pos['average'])*amount*pos['direction']
        margin = pos['margin']*amount/pos['quantity']
        pos['quantity'] -= amount
        pos['margin'] -= margin
        pos['fees'] += fee
        pos['net_pnl'] += gross-fee
        self.cash += margin+gross-fee
        pos['fills'].append({'time': ts, 'action': 'close', 'price': price, 'quantity': amount, 'fee': fee, 'reason': reason, 'signal_id': sid})
        if pos['quantity'] < self.instruments[pos['symbol']]['quantum']*.5:
            pos.update(closed_at=ts, outcome='win' if pos['net_pnl'] > 1e-8 else 'loss' if pos['net_pnl'] < -1e-8 else 'flat')
            self.cycles.append(deepcopy(pos))
            self.positions.pop(pos['symbol'], None)
            for order in self.pending:
                if order['symbol'] == pos['symbol'] and order['status'] == 'pending':
                    order['status'] = 'cancelled'

    def _tick(self, symbol, bar):
        """保守处理分钟内路径：既触发止损又触发止盈时优先止损。 @author wuyc"""
        ts, o, h, l, _ = bar
        for order in self.pending:
            if order['symbol'] == symbol and order['status'] == 'pending' and order['at'] <= ts:
                self._fill(order, bar)
        pos = self.positions.get(symbol)
        if not pos:
            return
        direction, stop = pos['direction'], pos['stop_loss']
        stop_hit = l <= stop if direction == 1 else h >= stop
        targets = [t for t in pos.get('take_profits', []) if not t.get('done')]
        target_hits = [t for t in targets if (h >= t['price'] if direction == 1 else l <= t['price'])]
        if stop_hit:
            pos['ambiguous_bars'] += int(bool(target_hits))
            self._close(pos, 1, min(o, stop) if direction == 1 else max(o, stop), ts, '保护止损（同分钟多条件时优先）')
            return
        # 保证金耗尽的近似保护不能当作交易所真实强平价。 @author wuyc
        adverse = l if direction == 1 else h
        if (adverse-pos['average'])*pos['quantity']*direction <= -pos['margin']:
            pos['assumptions'].append('触发模拟保证金耗尽保护；不含交易所维持保证金规则')
            self._close(pos, 1, pos['average']-direction*pos['margin']/pos['quantity'], ts, '模拟保证金耗尽')
            return
        for target in sorted(target_hits if ts >= pos.get('defer_tp_until', 0) else [], key=lambda t: t['price']*direction):
            target['done'] = True
            self._close(pos, target['fraction'], target['price'], ts, '计划止盈')
            if symbol not in self.positions:
                break
            if pos.get('breakeven_after_tp'):
                pos['stop_loss'] = pos['average']
                if (l <= pos['average'] if direction == 1 else h >= pos['average']):
                    pos['ambiguous_bars'] += 1
                    self._close(pos, 1, pos['average'], ts, '同分钟移动保本后保守平仓')
                    break


class ReplayManager:
    """持久化每位老师的最近回放，后台计算不占用采集线程。 @author wuyc"""

    def __init__(self, engine, history=None):
        self.engine, self.store = engine, engine.store
        self.history = history

    def state(self, user_id, details=False):
        """只返回本人结果，概览不携带大量分钟行情。 @author wuyc"""
        with self.store.tx() as db:
            jobs = self.store.list(db, user_id, 'replay', limit=500)
        if details:
            return jobs
        return [{k: v for k,v in j.items() if k != 'result'} | {'summary': j.get('result', {}).get('summary'),
                 'messages': j.get('result', {}).get('messages', []), 'coverage': j.get('result', {}).get('coverage')} for j in jobs]

    def start(self, user_id, config):
        """事务认领任务；历史结果独立存储，绝不触发普通订单执行。 @author wuyc"""
        source = str(config.get('source_id', ''))
        days = config.get('days', 7)
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 30:
            raise ValueError('回放范围请选择1到30天')
        policy = config.get('tp_policy', 'strict')
        if policy not in ('strict', 'equal'):
            raise ValueError('止盈策略无效')
        auto = config.get('auto_refresh', True)
        if not isinstance(auto, bool):
            raise ValueError('自动刷新必须是布尔值')
        end = int(time.time())//60*60
        with self.store.tx() as db:
            channel = self.store.get(db, user_id, source)
            if not channel or not any(c['id'] == source for c in self.store.list(db, user_id, 'channel', limit=500)):
                raise ValueError('请选择本人已添加的老师')
            oid = f'replay:{user_id}:{source}'
            old = self.store.get(db, user_id, oid) or {}
            if old.get('status') == 'running' and time.time()-old['updated_at'] < 1800:
                return {k: v for k,v in old.items() if k != 'result'}
            # 同一个用户同时只跑一个任务，防止批量耗尽行情请求配额。 @author wuyc
            if any(j['status'] == 'running' and time.time()-j['updated_at'] < 1800 for j in self.store.list(db,user_id,'replay')):
                raise ValueError('已有老师正在回放，完成后再运行下一位')
            job = self.store.put(db, user_id, 'replay', {**old, 'id': oid, 'source_id': source, 'status': 'running',
                  'run_id': uuid.uuid4().hex, 'config': {'days': days, 'tp_policy': policy, 'auto_refresh': auto},
                  'start': end-days*86400, 'end': end, 'started_at': time.time(), 'error': '', 'settings': self.store.settings(db,user_id)})
            # 先按发送时间取所选窗口，避免更早的大量归档消息挤掉本次样本。 @author wuyc
            rows = db.execute("""SELECT data FROM ft_objects WHERE user_id=? AND kind='signal' AND source_id=?
                AND json_extract(data,'$.message_time')>=? AND json_extract(data,'$.message_time')<?
                AND COALESCE(json_extract(data,'$.origin'),'')<>'manual'
                ORDER BY json_extract(data,'$.message_time') ASC,id ASC LIMIT 5001""",
                (int(user_id), source, job['start'], job['end'])).fetchall()
            signals = [json.loads(row['data']) for row in rows]
        threading.Thread(target=self._work, args=(user_id,job,channel,signals), daemon=True, name='HistoricalReplay').start()
        return {k:v for k,v in job.items() if k != 'result'}

    def _work(self, user_id, job, channel, signals):
        """网络失败只标记回放失败；保留上次结果及实时账户数据。 @author wuyc"""
        try:
            if len(signals) > 5000:
                raise ValueError('所选日期内该老师消息超过5000条，请缩短回放天数')
            selected = [s for s in signals if job['start'] <= s['message_time'] < job['end'] and s.get('origin') != 'manual']
            history = self.history or HistoryMarket(self.engine.market, self.store.path)
            result = ReplaySimulation(job['settings'], job['start'], job['end']).run(selected, channel.get('parser','auto'), job['config']['tp_policy'], history)
            job.update(status='completed', result=result, completed_at=time.time(), result_end=job['end'])
        except Exception as exc:
            job.update(status='failed', error=str(exc) if isinstance(exc,ValueError) else '历史回放未完成，请检查OKX行情连接后重试')
        with self.store.tx() as db:
            current = self.store.get(db,user_id,job['id'])
            if current and current.get('run_id') == job['run_id']:
                self.store.put(db,user_id,'replay',job)

    def refresh_due(self):
        """已开启回放的老师每五分钟重算一次；服务器重启后恢复。 @author wuyc"""
        with self.store.tx() as db:
            users = [r[0] for r in db.execute("SELECT DISTINCT user_id FROM ft_objects WHERE kind='replay'")]
        for user_id in users:
            for job in self.state(user_id):
                if job.get('config',{}).get('auto_refresh') and time.time()-job['updated_at'] >= 300:
                    try:
                        self.start(user_id, {'source_id':job['source_id'], **job['config']})
                    except ValueError:
                        pass
