"""OKX 实盘执行与成交核对；默认关闭，禁止将提交成功当成成交。@author wuyc"""
import math
import os
import time
import uuid

from .engine import stable_id, finite


def client_for(user_id, credential_id):
    """只读取当前用户的OKX凭据，并固定访问OKX官方主机。"""
    from app.services.exchange_execution import _load_credential_config
    from app.services.live_trading.okx import OkxClient
    cfg = _load_credential_config(int(credential_id), user_id=int(user_id)) if credential_id else {}
    if str(cfg.get('exchange_id') or cfg.get('exchangeId') or '').lower() != 'okx':
        raise ValueError('请选择本人已有的OKX永续账户凭据')
    return OkxClient(api_key=cfg.get('api_key') or cfg.get('apiKey', ''),
                     secret_key=cfg.get('secret_key') or cfg.get('secret', ''),
                     passphrase=cfg.get('passphrase') or cfg.get('password', ''),
                     base_url='https://www.okx.com', simulated_trading=False)


def validate_live_configuration(user_id, credential_id):
    """启用前确认专用账户、单向持仓和服务器实盘开关。"""
    if os.getenv('FOLLOW_ALLOW_LIVE_TRADING', 'false').lower() != 'true':
        raise ValueError('实盘尚未开放：先完成模拟观察，再在服务器.env设置FOLLOW_ALLOW_LIVE_TRADING=true')
    client = client_for(user_id, credential_id)
    cfg = client.get_account_config()
    if cfg.get('posMode') != 'net_mode':
        raise ValueError('本功能需要OKX单向持仓模式，请使用专用子账户，避免混入手工交易')
    return {'account_uid': str(cfg.get('uid') or ''), 'credential_id': int(credential_id)}


def _context(engine, user_id, source_id):
    """选择来源专属账户，两个老师禁止共用同一实盘子账户。"""
    with engine.store.tx() as db:
        cfg = engine.store.settings(db, user_id)
        channel = engine.store.get(db, user_id, source_id)
    if not channel or not channel.get('auto_live') or not cfg.get('live_enabled'):
        raise ValueError('本频道实盘自动跟单未启用')
    credential = channel.get('credential_id') or cfg.get('credential_id')
    details = validate_live_configuration(user_id, credential)
    return cfg, channel, client_for(user_id, credential), details


def _owned_position_check(client, symbol, position, contract_value):
    """交易所仓位必须与本账本一致，否则阻止误平其他策略的仓位。"""
    data = client.get_positions(inst_id=symbol).get('data', [])
    actual = sum(float(p.get('pos') or 0) * contract_value for p in data if p.get('posSide') == 'net')
    expected = 0 if not position else position['quantity'] * (1 if position['side'] == 'long' else -1)
    if abs(actual - expected) > max(1e-9, contract_value * 1e-5):
        raise ValueError('交易所仓位与本网站账本不一致，已阻止交易，请人工核对手工单或保护单成交')


def execute_live(engine, user_id, signal_id, plan, quote):
    """持久化执行意图后下单，超时只核对原clOrdId，绝不盲目重发。"""
    store = engine.store
    with store.tx() as db:
        signal = store.get(db, user_id, signal_id)
    cfg, channel, client, details = _context(engine, user_id, signal['source_id'])
    if cfg['paused']:
        raise ValueError('跟单已暂停')
    if plan['action'] in ('cancel',) or plan.get('cancel_pending'):
        cancel_pending(engine, user_id, signal['source_id'], client, plan.get('symbol'))
        if plan['action'] == 'cancel':
            return _finish_signal(engine, user_id, signal_id)
    with store.tx() as db:
        positions = store.list(db, user_id, 'position', signal['source_id'], 'live', 'open')
    matches = [p for p in positions if p['symbol'] == plan.get('symbol') and
               (not plan.get('side') or p['side'] == plan['side'])]
    if plan['action'] == 'update':
        if len(matches) != 1:
            raise ValueError('没有唯一的实盘持仓，不能修改保护单')
        amend_protection(engine, user_id, matches[0], plan, quote, client)
        return _finish_signal(engine, user_id, signal_id)
    if plan['action'] in ('reduce', 'close'):
        if len(matches) != 1:
            raise ValueError('没有唯一的实盘持仓，不能猜测平仓对象')
        _submit_close(engine, user_id, matches[0], quote,
                      1 if plan['action'] == 'close' else plan['fraction'], signal_id, client)
        return _finish_signal(engine, user_id, signal_id)
    if len(plan.get('legs', [])) != 1:
        raise ValueError('实盘每次仅接受一档入场；多档计划请拆分确认，避免部分提交')
    if plan['action'] == 'add' and len(matches) != 1:
        raise ValueError('实盘加仓需要本频道已有对应持仓')
    if plan['action'] == 'open' and matches:
        raise ValueError('已有同标的实盘持仓，请确认加仓语义')
    leg = plan['legs'][0]
    if leg['kind'] == 'market' and leg.get('price') and abs(quote['last'] / leg['price'] - 1) * 100 > cfg['max_slippage_pct']:
        raise ValueError('实价偏离参考价，禁止追价')
    position = matches[0] if matches else None
    _owned_position_check(client, quote['symbol'], position, quote['contract_value'])
    if not position:
        cleanup_closed_protections(engine, user_id, signal['source_id'], client, quote['symbol'])
        pending = client._signed_request('GET', '/api/v5/trade/orders-pending', params={'instId': quote['symbol']}).get('data', [])
        if pending:
            raise ValueError('OKX存在未归属本持仓的挂单，请先人工核对')
    with store.tx() as db:
        latest_cfg = store.settings(db, user_id)
        if latest_cfg['paused'] or not latest_cfg['live_enabled']:
            raise ValueError('实盘已暂停')
        wallet = engine.wallet(db, user_id, signal['source_id'], 'live', cfg)
        leverage = position['leverage'] if position else min(leg.get('leverage') or cfg['max_leverage'], cfg['max_leverage'])
        reference = leg.get('price') or quote['last']
        quantity = position['quantity'] * plan['fraction'] if plan['action'] == 'add' else \
            wallet['cash'] * min(leg.get('margin_pct') or cfg['margin_pct'], cfg['margin_pct']) / 100 * leverage / reference
        quantity = math.floor((quantity + 1e-12) / quote['quantum']) * quote['quantum']
        margin = quantity * reference / leverage
        if quantity < quote['minimum'] or margin * 1.02 > wallet['cash'] or \
                sum(p['margin'] for p in positions) + margin > wallet['initial_balance'] * cfg['max_exposure_pct'] / 100:
            raise ValueError('实盘资金、占用上限或最小数量检查未通过')
        stop = plan.get('stop_loss') or reference * (1 - cfg['default_stop_pct'] / 100 * (1 if plan['side'] == 'long' else -1))
        if (plan['side'] == 'long' and stop >= reference) or (plan['side'] == 'short' and stop <= reference):
            raise ValueError('止损方向无效')
        oid = stable_id('live', user_id, signal_id)
        existing = store.get(db, user_id, oid)
        if existing:
            return signal
        active = [o for o in store.list(db, user_id, 'order', signal['source_id'], 'live')
                  if o['symbol'] == quote['symbol'] and o['status'] in ('submitting', 'submitted', 'unknown', 'partially_filled')]
        if active:
            raise ValueError('该实盘合约还有未核对完成的订单')
        order = {'id': oid, 'source_id': signal['source_id'], 'mode': 'live', 'signal_id': signal_id,
                 'symbol': quote['symbol'], 'side': plan['side'], 'action': plan['action'],
                 'kind': leg['kind'], 'price': leg.get('price'), 'quantity': quantity,
                 'leverage': leverage, 'stop_loss': stop, 'take_profits': plan.get('take_profits', []),
                 'contract_value': quote['contract_value'], 'credential_id': details['credential_id'],
                 'position_id': (position or {}).get('id') or stable_id('live_position', oid),
                 'status': 'submitting', 'applied_quantity': 0.0, 'applied_notional': 0.0,
                 'applied_fee': 0.0, 'stop_algo_id': stable_id('stop', oid),
                 'expires_at': time.time() + cfg['pending_ttl_seconds']}
        store.put(db, user_id, 'order', order)
    try:
        client.set_leverage(inst_id=quote['symbol'], lever=leverage, mgn_mode='isolated', pos_side='net')
        body = {'instId': quote['symbol'], 'tdMode': 'isolated', 'posSide': 'net',
                'side': 'buy' if plan['side'] == 'long' else 'sell', 'ordType': leg['kind'],
                'sz': format(quantity / quote['contract_value'], '.12g'), 'clOrdId': oid,
                'attachAlgoOrds': [{'attachAlgoClOrdId': order['stop_algo_id'],
                                    'slTriggerPx': format(stop, '.12g'), 'slOrdPx': '-1', 'slTriggerPxType': 'last'}]}
        if leg['kind'] == 'limit':
            body['px'] = format(leg['price'], '.12g')
        response = client._signed_request('POST', '/api/v5/trade/order', json_body=body)
        data = (response.get('data') or [{}])[0]
        if str(data.get('sCode', '0')) != '0' or not data.get('ordId'):
            raise ValueError('OKX未接受订单')
        with store.tx() as db:
            order = store.get(db, user_id, oid)
            order.update(status='submitted', exchange_order_id=str(data['ordId']))
            store.put(db, user_id, 'order', order)
    except Exception:
        with store.tx() as db:
            order = store.get(db, user_id, oid)
            order.update(status='unknown', reason='提交结果待核对，禁止自动重发；后台按原订单号查询')
            store.put(db, user_id, 'order', order)
    reconcile_order(engine, user_id, oid, client)
    return _finish_signal(engine, user_id, signal_id)


def _finish_signal(engine, user_id, signal_id):
    """记录执行请求已处理，具体成交以订单核对结果为准。"""
    with engine.store.tx() as db:
        signal = engine.store.get(db, user_id, signal_id)
        signal.update(status='executed', reason='实盘执行请求已记录；以OKX成交核对记录为准')
        engine.store.put(db, user_id, 'receipt', {'id': stable_id('receipt', user_id, signal_id, 'live'),
                                                'source_id': signal['source_id'], 'mode': 'live'})
        return engine.store.put(db, user_id, 'signal', signal)


def _submit_close(engine, user_id, position, quote, fraction, key, client):
    """只减仓订单只能关闭网站已归属的仓位，保存意图后才调用交易所。"""
    fraction = finite(fraction, '平仓比例', .000001, 1)
    quantity = position['quantity'] if fraction == 1 else math.floor(
        (position['quantity'] * fraction + 1e-12) / quote['quantum']) * quote['quantum']
    if quantity < quote['minimum']:
        raise ValueError('平仓数量低于最小数量')
    _owned_position_check(client, position['symbol'], position, quote['contract_value'])
    oid = stable_id('liveclose', user_id, position['id'], key)
    with engine.store.tx() as db:
        if engine.store.get(db, user_id, oid):
            return
        active = [o for o in engine.store.list(db, user_id, 'order', position['source_id'], 'live')
                  if o['symbol'] == position['symbol'] and o['status'] in ('submitting', 'submitted', 'unknown', 'partially_filled')]
        if active:
            raise ValueError('该合约还有待核对订单，请等待成交核对')
        order = {'id': oid, 'source_id': position['source_id'], 'mode': 'live', 'symbol': position['symbol'],
                 'side': position['side'], 'action': 'close', 'kind': 'market', 'quantity': quantity,
                 'position_id': position['id'], 'contract_value': quote['contract_value'],
                 'credential_id': position['credential_id'], 'leverage': position['leverage'],
                 'signal_id': key, 'status': 'submitting', 'applied_quantity': 0.0,
                 'applied_notional': 0.0, 'applied_fee': 0.0, 'expires_at': time.time() + 300}
        engine.store.put(db, user_id, 'order', order)
    try:
        response = client._signed_request('POST', '/api/v5/trade/order', json_body={
            'instId': position['symbol'], 'tdMode': 'isolated', 'posSide': 'net',
            'side': 'sell' if position['side'] == 'long' else 'buy', 'ordType': 'market',
            'reduceOnly': True, 'sz': format(quantity / quote['contract_value'], '.12g'), 'clOrdId': oid})
        data = (response.get('data') or [{}])[0]
        if str(data.get('sCode', '0')) != '0' or not data.get('ordId'):
            raise ValueError('OKX未接受平仓请求')
        order.update(status='submitted', exchange_order_id=str(data['ordId']))
    except Exception:
        order.update(status='unknown', reason='平仓提交结果待核对，禁止自动重发')
    with engine.store.tx() as db:
        engine.store.put(db, user_id, 'order', order)
    reconcile_order(engine, user_id, oid, client)


def reconcile_order(engine, user_id, order_id, client=None):
    """按累计成交量的增量入账，支持部分成交和服务重启后的重复核对。"""
    store = engine.store
    with store.tx() as db:
        order = store.get(db, user_id, order_id)
    client = client or client_for(user_id, order['credential_id'])
    try:
        detail = client.get_order(inst_id=order['symbol'], **(
            {'ord_id': order['exchange_order_id']} if order.get('protective_child') else {'cl_ord_id': order['id']}))
    except Exception:
        return
    if not detail:
        return
    total_qty = float(detail.get('accFillSz') or 0) * order['contract_value']
    total_notional = total_qty * float(detail.get('avgPx') or 0)
    # OKX费用负数为支出，返佣正数为收入；保留符号。
    if detail.get('feeCcy') not in (None, '', 'USDT'):
        return
    total_fee = -float(detail.get('fee') or 0)
    fill_time = float(detail.get('fillTime') or detail.get('uTime') or time.time() * 1000) / 1000
    with store.tx() as db:
        order = store.get(db, user_id, order_id)
        delta = total_qty - order['applied_quantity']
        fee_delta = total_fee - order['applied_fee']
        if delta > 1e-12:
            price = (total_notional - order['applied_notional']) / delta
            settings = store.settings(db, user_id)
            wallet = engine.wallet(db, user_id, order['source_id'], 'live', settings)
            position = store.get(db, user_id, order['position_id'])
            if order['action'] != 'close':
                if position is None:
                    position = {'id': order['position_id'], 'cycle_id': stable_id('cycle', order['position_id']),
                                'source_id': order['source_id'], 'mode': 'live', 'symbol': order['symbol'],
                                'side': order['side'], 'quantity': 0.0, 'average': 0.0, 'margin': 0.0,
                                'realized_pnl': 0.0, 'fees': 0.0, 'status': 'open', 'opened_at': fill_time,
                                'leverage': order['leverage'], 'credential_id': order['credential_id'],
                                'stop_loss': order['stop_loss'], 'take_profits': order.get('take_profits', []), 'tp_done': []}
                margin = delta * price / order['leverage']
                position['average'] = (position['average'] * position['quantity'] + delta * price) / (position['quantity'] + delta)
                position['quantity'] += delta
                position['margin'] += margin
                position['realized_pnl'] -= fee_delta
                wallet['cash'] -= margin + fee_delta
                wallet['realized_pnl'] -= fee_delta
            else:
                if not position or position['quantity'] + 1e-9 < delta:
                    order.update(status='needs_reconciliation', reason='平仓成交与本地持仓不一致，请人工核对')
                    store.put(db, user_id, 'order', order)
                    return
                pnl = delta * (price - position['average']) * (1 if position['side'] == 'long' else -1)
                release = position['margin'] * delta / position['quantity']
                position['quantity'] -= delta
                position['margin'] -= release
                position['realized_pnl'] += pnl - fee_delta
                wallet['cash'] += release + pnl - fee_delta
                wallet['realized_pnl'] += pnl - fee_delta
                store.put(db, user_id, 'fill', {'source_id': order['source_id'], 'mode': 'live',
                    'position_id': position['id'], 'symbol': order['symbol'], 'side': order['side'],
                    'quantity': delta, 'entry_price': position['average'], 'price': price,
                    'gross_pnl': pnl, 'fee': fee_delta, 'net_pnl': pnl - fee_delta,
                    'closed_at': fill_time, 'reason': 'okx_fill', 'status': 'filled'})
                if position['quantity'] < 1e-10:
                    position.update(status='closed', quantity=0.0, margin=0.0, closed_at=fill_time, unrealized_pnl=0)
                    net = position['realized_pnl']
                    store.put(db, user_id, 'cycle', {'id': position['cycle_id'], 'source_id': position['source_id'],
                        'mode': 'live', 'symbol': position['symbol'], 'side': position['side'], 'net_pnl': net,
                        'fees': position['fees'] + fee_delta, 'opened_at': position['opened_at'],
                        'closed_at': position['closed_at'], 'status': 'closed',
                        'outcome': 'win' if net > 1e-8 else 'loss' if net < -1e-8 else 'flat'})
            position['fees'] += fee_delta
            wallet['fees'] += fee_delta
            position.update(mark_price=price, quote_time=time.time(), unrealized_pnl=0)
            store.put(db, user_id, 'position', position)
            store.put(db, user_id, 'wallet', wallet)
        elif abs(fee_delta) > 1e-12:
            # 部分交易所最终费用晚于成交数量到达，仍按差额修正净盈亏。@author wuyc
            position = store.get(db, user_id, order['position_id'])
            if position:
                wallet = engine.wallet(db, user_id, order['source_id'], 'live', store.settings(db, user_id))
                position['realized_pnl'] -= fee_delta
                position['fees'] += fee_delta
                wallet['cash'] -= fee_delta
                wallet['realized_pnl'] -= fee_delta
                wallet['fees'] += fee_delta
                cycle = store.get(db, user_id, position['cycle_id'])
                if cycle:
                    net = position['realized_pnl']
                    cycle.update(net_pnl=net, fees=position['fees'],
                                 outcome='win' if net > 1e-8 else 'loss' if net < -1e-8 else 'flat')
                    store.put(db, user_id, 'cycle', cycle)
                store.put(db, user_id, 'position', position)
                store.put(db, user_id, 'wallet', wallet)
        order.update(applied_quantity=total_qty, applied_notional=total_notional, applied_fee=total_fee,
                     fill_price=float(detail.get('avgPx') or 0), exchange_state=detail.get('state'),
                     status={'live': 'submitted', 'partially_filled': 'partially_filled',
                             'filled': 'filled', 'canceled': 'cancelled', 'mmp_canceled': 'cancelled'}.get(detail.get('state'), 'unknown'))
        if order['status'] in ('filled', 'cancelled'):
            order.setdefault('finalized_at', time.time())
        store.put(db, user_id, 'order', order)


def protection_orders(engine, user_id, position):
    """只查找本持仓开仓时保存的保护单标识，不接管其他策略订单。@author wuyc"""
    with engine.store.tx() as db:
        return [o for o in engine.store.list(db, user_id, 'order', position['source_id'], 'live', limit=100000)
                if o.get('position_id') == position['id'] and o.get('stop_algo_id')]


def reconcile_protection(engine, user_id, position, client):
    """发现交易所保护单派生的成交订单并复用增量入账，重启不重复计数。@author wuyc"""
    for parent in protection_orders(engine, user_id, position):
        response = client._signed_request('GET', '/api/v5/trade/order-algo',
                                          params={'algoClOrdId': parent['stop_algo_id']})
        for algo in response.get('data') or []:
            if algo.get('instId') != position['symbol'] or algo.get('algoClOrdId') != parent['stop_algo_id']:
                raise ValueError('保护单归属不匹配')
            if algo.get('state') == 'order_failed':
                raise ValueError('交易所保护单失败，请立即核对OKX仓位')
            ids = algo.get('ordIdList') or ([algo['ordId']] if algo.get('ordId') else [])
            for exchange_id in ids:
                oid = stable_id('protective_fill', user_id, exchange_id)
                with engine.store.tx() as db:
                    if not engine.store.get(db, user_id, oid):
                        child = {**parent, 'id': oid, 'exchange_order_id': str(exchange_id),
                                 'action': 'close', 'kind': 'market', 'protective_child': True,
                                 'status': 'submitted', 'applied_quantity': 0.0,
                                 'applied_notional': 0.0, 'applied_fee': 0.0,
                                 'reason': '交易所保护止损派生成交'}
                        child.pop('stop_algo_id', None)
                        engine.store.put(db, user_id, 'order', child)
                reconcile_order(engine, user_id, oid, client)


def amend_protection(engine, user_id, position, plan, quote, client):
    """按明确价格修改原保护单，失败时保留旧止损，不撤销后重建。@author wuyc"""
    _owned_position_check(client, position['symbol'], position, quote['contract_value'])
    stop = position['average'] if plan.get('move_breakeven') else plan.get('stop_loss')
    stop = finite(stop, '保护止损价格', .000000001)
    if (position['side'] == 'long' and stop >= quote['last']) or (position['side'] == 'short' and stop <= quote['last']):
        raise ValueError('新止损已越过当前价格，请确认是否应立即平仓')
    parents = protection_orders(engine, user_id, position)
    if not parents:
        raise ValueError('尚未找到本持仓的交易所保护单，请等待开仓完全成交')
    for parent in parents:
        result = client._signed_request('POST', '/api/v5/trade/amend-algos', json_body={
            'instId': position['symbol'], 'algoClOrdId': parent['stop_algo_id'],
            'newSlTriggerPx': format(stop, '.12g'), 'newSlOrdPx': '-1', 'cxlOnFail': False})
        if not result.get('data') or any(str(x.get('sCode')) != '0' for x in result['data']):
            raise ValueError('保护单修改待核对，未撤销原止损，请在OKX检查各档保护价格')
    with engine.store.tx() as db:
        current = engine.store.get(db, user_id, position['id'])
        current['stop_loss'] = stop
        engine.store.put(db, user_id, 'position', current)


def cleanup_closed_protections(engine, user_id, source_id, client, symbol=None):
    """完整平仓后撤销本持仓残余保护单，清理失败时禁止再次开同标的。@author wuyc"""
    with engine.store.tx() as db:
        closed = engine.store.list(db, user_id, 'position', source_id, 'live', 'closed', limit=100000)
    for position in closed:
        if position.get('protection_cleaned') or (symbol and position['symbol'] != symbol):
            continue
        for parent in protection_orders(engine, user_id, position):
            rows = client._signed_request('GET', '/api/v5/trade/order-algo',
                params={'algoClOrdId': parent['stop_algo_id']}).get('data') or []
            if not rows:
                raise ValueError('旧保护单状态尚未核对，禁止新开仓')
            for algo in rows:
                if algo.get('algoClOrdId') != parent['stop_algo_id'] or algo.get('instId') != position['symbol']:
                    raise ValueError('保护单归属不匹配')
                if algo.get('state') in ('live', 'pause'):
                    result = client._signed_request('POST', '/api/v5/trade/cancel-algos', json_body=[{
                        'instId': position['symbol'], 'algoClOrdId': parent['stop_algo_id']}])
                    if not result.get('data') or any(str(x.get('sCode')) != '0' for x in result['data']):
                        raise ValueError('残余保护单撤销未确认，禁止新开仓')
        with engine.store.tx() as db:
            current = engine.store.get(db, user_id, position['id'])
            current['protection_cleaned'] = True
            engine.store.put(db, user_id, 'position', current)


def cancel_pending(engine, user_id, source_id, client, symbol=None):
    """只撤销本来源本网站已记录的挂单。"""
    with engine.store.tx() as db:
        orders = engine.store.list(db, user_id, 'order', source_id, 'live')
    for order in orders:
        if order['status'] not in ('submitted', 'partially_filled') or (symbol and order['symbol'] != symbol):
            continue
        client.cancel_order(market_type='swap', symbol=order['symbol'], cl_ord_id=order['id'])
        reconcile_order(engine, user_id, order['id'], client)


def close_live_position(engine, user_id, position_id, quote, fraction):
    """手动平仓不要求继续允许新开仓，但需要可用的专属交易凭据。"""
    with engine.store.tx() as db:
        position = engine.store.get(db, user_id, position_id)
    client = client_for(user_id, position['credential_id'])
    _submit_close(engine, user_id, position, quote, fraction, 'manual:' + uuid.uuid4().hex, client)
    return {'status': 'submitted', 'message': '请等待OKX成交核对'}


def tick_live(engine):
    """后台核对所有未完成订单，跟踪实价并触发已确认的止盈计划。"""
    with engine.store.tx() as db:
        users = [r[0] for r in db.execute("SELECT DISTINCT user_id FROM ft_objects WHERE mode='live'")]
    for user_id in users:
        with engine.store.tx() as db:
            orders = engine.store.list(db, user_id, 'order', mode='live')
        for order in orders:
            if order['status'] in ('submitting', 'submitted', 'unknown', 'partially_filled') or (
                    order.get('finalized_at') and time.time() - order['finalized_at'] < 120):
                reconcile_order(engine, user_id, order['id'])
                if order.get('kind') == 'limit' and time.time() > order.get('expires_at', float('inf')):
                    try:
                        client = client_for(user_id, order['credential_id'])
                        client.cancel_order(market_type='swap', symbol=order['symbol'], cl_ord_id=order['id'])
                    except Exception:
                        pass
        with engine.store.tx() as db:
            positions = engine.store.list(db, user_id, 'position', mode='live', status='open')
        for position in positions:
            try:
                quote = engine.market.quote(position['symbol'])
                client = client_for(user_id, position['credential_id'])
                reconcile_protection(engine, user_id, position, client)
                with engine.store.tx() as db:
                    position = engine.store.get(db, user_id, position['id'])
                if position['status'] != 'open':
                    continue
                _owned_position_check(client, position['symbol'], position, quote['contract_value'])
                with engine.store.tx() as db:
                    latest = engine.store.get(db, user_id, position['id'])
                    latest.update(mark_price=quote['last'], quote_time=quote['timestamp'], quote_error='',
                                  unrealized_pnl=latest['quantity'] * (quote['last'] - latest['average']) *
                                  (1 if latest['side'] == 'long' else -1))
                    engine.store.put(db, user_id, 'position', latest)
                price = quote['bid'] if position['side'] == 'long' else quote['ask']
                for index, target in enumerate(position['take_profits']):
                    hit = price >= target['price'] if position['side'] == 'long' else price <= target['price']
                    if hit and index not in position['tp_done']:
                        _submit_close(engine, user_id, position, quote, target['fraction'], f'tp:{index}', client)
                        with engine.store.tx() as db:
                            current = engine.store.get(db, user_id, position['id'])
                            current['tp_done'].append(index)
                            engine.store.put(db, user_id, 'position', current)
                        break
            except Exception:
                with engine.store.tx() as db:
                    current = engine.store.get(db, user_id, position['id'])
                    if current:
                        current['quote_error'] = '实盘仓位/行情待核对；请检查OKX保护单和手工交易，禁止盲目重发'
                        engine.store.put(db, user_id, 'position', current)
