"""两类中文频道信号解析；行情回顾和持仓快照不会被当作开仓。@author wuyc"""
import re

NUM = r'(\d[\d,]*(?:\.\d+)?)'
PARSER_VERSION = 3
ALIASES = {'比特币': 'BTC', '以太坊': 'ETH', '黄金': 'XAU'}


def number(text, pattern, default=None):
    """提取带千分位的数值。"""
    match = re.search(pattern, text, re.I)
    return float(match.group(1).replace(',', '')) if match else default


def symbol_of(text):
    """只接受明确写出的USDT标的，不从其他频道猜测。"""
    match = re.search(r'\b([A-Z0-9]{2,12})\s*[-/]?\s*USDT(?:\.P|[-/]SWAP)?\b', text, re.I)
    if match:
        return match.group(1).upper() + '-USDT-SWAP'
    match = re.search(r'\b(BTC|ETH|SOL|XAU|XAUT|DOGE|XRP|BNB)\b', text, re.I)
    if match:
        return match.group(1).upper() + '-USDT-SWAP'
    for name, value in ALIASES.items():
        if name in text:
            return value + '-USDT-SWAP'
    return None


def sanma_message_role(text):
    """区分三马的新指令、原计划确认及行情叙述；数字本身不是交易指令。@author wuyc"""
    entry = re.search(r'(?m)^\s*(?:再)?挂(?:单)?\s*[:：]?\s*\d|(?m:^\s*\d[\d,.]*附近市价)', text)
    change = re.search(r'(?:止损|保护)\s*(?:改为|改到|调整到|移到|移至)|(?:现在|立即|本单|剩余仓位)[^\n。]{0,12}(?:平仓|止盈|减仓)|^\s*(?:(?:BTC|ETH|SOL)\s*)?(?:全部平仓|全平|清仓|移动止损)', text, re.M)
    confirmation = re.search(r'继续分批进场|按(?:照)?(?:原|之前|前面|上面).{0,16}(?:计划|策略|执行)|(?:原|之前).{0,12}(?:计划|策略).{0,8}不变|两个点位.{0,16}严格执行', text)
    if confirmation and not entry and not change:
        return 'confirmation', '确认前面的分批入场计划，沿用原挂单与止盈止损，不重复开仓或改单'
    narrative = re.search(r'复盘|行情分析|战绩汇报|速度汇报|我预计|我预测|这种行情|这垃圾行情|昨天.{0,30}(?:止盈点|空单|多单)|当时|曾经|回顾|到\s*\d+\s*目标了', text)
    if narrative and not entry and not change:
        return 'commentary', '行情叙述、目标播报或历史复盘，没有新的明确开平仓或改单指令'
    return None, None


def link_sanma_context(plan, earlier, timestamp, reply_to=None):
    """确认只关联同老师之前的开仓计划，不继承成新的交易动作。@author wuyc"""
    if plan.get('message_role') not in ('confirmation', 'commentary'):
        return plan
    candidates = [s for s in earlier if s['message_time'] < timestamp
                  and s['parsed'].get('action') == 'open'
                  and (not plan.get('symbol') or s['parsed'].get('symbol') == plan['symbol'])]
    if reply_to:
        candidates = [s for s in candidates if str(s.get('message_id')) == str(reply_to) or s['id'] == str(reply_to)]
    if candidates:
        previous = max(candidates, key=lambda s: (s['message_time'], s['id']))
        plan['context_signal_id'], plan['context_message_time'] = previous['id'], previous['message_time']
    return plan


def same_sanma_plan(left, right):
    """比较实际交易参数，忽略措辞、解析版本和展示字段。@author wuyc"""
    return all(left.get(k) == right.get(k) for k in ('action', 'symbol', 'side', 'legs', 'stop_loss', 'take_profits'))


def signal_order(signal):
    """发送时间相同时使用Telegram原始消息序号，不按采集时间或哈希排序。@author wuyc"""
    mid = str(signal.get('message_id', '')).rsplit(':', 1)[-1]
    return (signal['message_time'], int(mid) if mid.isdigit() else 0, str(signal['id']))


def parse_message(text, parser='auto'):
    """解析为可审查计划；存在多解时保留原因，禁止自动执行。"""
    text = (text or '').strip()[:16000]
    if parser == 'auto':
        parser = 'aoying' if re.search(r'【(?:原仓位|开仓量|加仓量|减仓量|持仓量)】', text) else 'sanma'
    out = {'version': PARSER_VERSION, 'action': 'ignore', 'symbol': None, 'side': None,
           'legs': [], 'stop_loss': None, 'take_profits': [], 'fraction': 1.0,
           'move_breakeven': False, 'cancel_pending': False, 'review_reasons': []}
    if not text:
        out['summary'] = '空消息或仅图片，需人工查看'
        return out
    if parser == 'sanma':
        role, explanation = sanma_message_role(text)
        if role:
            out.update(message_role=role, summary=explanation, requires_review=False, symbol=symbol_of(text))
            return out
    # 熬鹰消息中的下方快照可能有多个标的，只解析顶部本次变动。
    header = re.split(r'当前持仓|持仓快照', text)[0] if parser == 'aoying' else text
    out['symbol'] = symbol_of(header)
    if re.search(r'做空|开空|空单|挂单空|·\s*空|：\s*空', header):
        out['side'] = 'short'
    elif re.search(r'做多|开多|多单|挂单多|·\s*多|：\s*多', header):
        out['side'] = 'long'
    out['stop_loss'] = number(header, r'(?:止损(?:价格|价位)?|SL)\s*[：:\s]*' + NUM)
    out['cancel_pending'] = bool(re.search(r'撤掉.*挂单|撤销.*挂单|取消.*挂单', header))
    if re.search(r'二选一|两个都做|或者|或\d|睡觉挂|移动保本', header):
        out['review_reasons'].append('包含条件、替代方案或仓位比例歧义，请人工确认')
    if parser == 'aoying':
        if re.search(r'加仓\s*[：:]|【加仓量】', header):
            out['action'] = 'add'
        elif re.search(r'减仓\s*[：:]|【减仓量】', header):
            out['action'] = 'reduce'
        elif re.search(r'平仓\s*[：:]|全部平仓|清仓', header):
            out['action'] = 'close'
        elif re.search(r'开仓\s*[：:]|【开仓量】', header):
            out['action'] = 'open'
        else:
            out['action'] = 'snapshot'
        old = number(header, r'【原仓位】\s*' + NUM)
        new = number(header, r'【现仓位】\s*' + NUM)
        change = number(header, r'【(?:加仓量|减仓量|开仓量)】\s*' + NUM)
        out.update(source_old_size=old, source_new_size=new, source_change=change)
        out['reference_price'] = number(header, r'【本次(?:加仓|减仓|开仓|平仓)均价】\s*' + NUM)
        if out['action'] in ('add', 'reduce'):
            if old and old > 0 and change and change > 0:
                out['fraction'] = min(change / old, 1.0) if out['action'] == 'reduce' else change / old
            else:
                out['review_reasons'].append('缺少原仓位或变动数量，无法计算跟随比例')
        if out['action'] in ('open', 'add'):
            out['legs'] = [{'kind': 'market', 'price': out['reference_price'],
                            'margin_pct': None, 'leverage': None}]
        # 保留下方完整快照用于展示，但不将其变成额外订单。
        out['snapshot'] = []
        for match in re.finditer(r'([A-Z0-9]+)USDT\s*[·:：]\s*(空|多)\s*\n?【持仓量】\s*' + NUM + r'.*?【持仓均价】\s*' + NUM, text, re.S):
            out['snapshot'].append({'symbol': match.group(1) + '-USDT-SWAP',
                                    'side': 'short' if match.group(2) == '空' else 'long',
                                    'size': float(match.group(3).replace(',', '')),
                                    'average': float(match.group(4).replace(',', ''))})
    else:
        # 先识别明确的后续动作，避免“提前布局”盈利回顾再次开仓。
        # 入场计划的止盈描述不代表立即平仓；先排除这些计划行。@author wuyc
        # “挂47000”与“再挂48388”均为入场；止盈行的“睡觉挂”不能成为入场档。@author wuyc
        entry_lines = [line for line in header.splitlines()
                       if not re.search(r'第[一二三四五六\d]+止盈|^\s*(?:止盈|止损)', line)]
        has_entry = bool(re.search(r'市价进|(?:再)?挂(?:单)?\s*[:：]?\s*\d|限价挂单|开[多空]\s*[:：]?\s*\d', '\n'.join(entry_lines)))
        instruction = '\n'.join(line for line in header.splitlines() if not re.search(r'第[一二三四五六\d]+止盈', line))
        partial = None if has_entry else re.search(r'(?:止盈|减仓|平仓)\s*(\d+(?:\.\d+)?)%\s*(?:仓位|持仓)', instruction)
        if partial:
            out['action'], out['fraction'] = 'reduce', float(partial.group(1)) / 100
        elif not has_entry and re.search(r'全部平仓|全平|清仓|全部止盈|全止盈|全部止损', instruction):
            out['action'] = 'close'
        elif re.search(r'(?:止损|保护)\s*(?:改为|改到|调整到|移到|移至)|移动止损|移保本', header):
            out['action'] = 'update'
            out['move_breakeven'] = '保本' in header
            if not out['stop_loss'] and not out['move_breakeven']:
                out['stop_loss'] = number(header, r'(?:改为|到|至)\s*' + NUM)
        elif re.search(r'提前布局|目前利润|盈利\d|收益率|连胜|战绩|速度汇报', header) and not has_entry and not re.search(r'开空|开多', header):
            out['action'] = 'ignore'
        elif has_entry or re.search(r'市价|限价|挂单|进场|开空|开多|做空|做多', header):
            out['action'] = 'add' if '加仓' in header and not '再挂' in header else 'open'
            for line in entry_lines:
                if not re.search(r'市价进|挂\s*[:：]?\s*\d|挂单|限价|进场|开空|开多|做空|做多', line):
                    continue
                # 避免把 BTC 做空(策略8连胜了) 中的8识别为开仓价格。
                entry = number(line, r'(?:再挂|挂(?:单)?|限价(?:挂单)?|市价(?:进场)?|进场)\s*[：:\s]*' + NUM)
                if entry is None:
                    entry = number(line, r'(?<![A-Z0-9])' + NUM + r'\s*(?:附近|市价|限价|进场|开空|开多)')
                if entry is None and not re.search(r'市价(?:进场|进|开)', line):
                    continue
                out['legs'].append({'kind': 'limit' if re.search(r'挂|限价', line) else 'market',
                                    'price': entry, 'margin_pct': number(line, NUM + r'%\s*保证金'),
                                    'leverage': number(line, NUM + r'\s*倍')})
            if not out['legs']:
                out['review_reasons'].append('缺少明确入场价格或市价指令')
        elif out['cancel_pending']:
            out['action'] = 'cancel'
        for line in header.splitlines():
            price = number(line, r'(?:第[一二三四五六\d]+止盈|止盈价(?:格)?)[^\d\n]{0,15}' + NUM)
            if price:
                out['take_profits'].append({'price': price, 'fraction': None})
        if out['take_profits']:
            out['review_reasons'].append('多档止盈未明确每档减仓比例，请确认后执行')
    if out['action'] not in ('ignore', 'snapshot', 'cancel') and not out['symbol']:
        out['review_reasons'].append('缺少明确交易标的，不能跨标的猜测')
    if out['action'] in ('open', 'add') and not out['side']:
        out['review_reasons'].append('缺少做多/做空方向')
    if not 0 < out['fraction'] <= (100 if out['action'] == 'add' else 1):
        out['review_reasons'].append('仓位比例无效')
    out['summary'] = {'open': '开仓计划', 'add': '按原持仓比例加仓', 'reduce': '部分平仓',
                      'close': '全部平仓', 'cancel': '撤销本频道挂单', 'update': '更新保护条件',
                      'snapshot': '持仓快照（只观察）', 'ignore': '资讯/回顾（不交易）'}[out['action']]
    out['requires_review'] = bool(out['review_reasons'])
    if parser == 'sanma':
        out['message_role'] = {'open': 'opening', 'add': 'management', 'reduce': 'management',
                               'close': 'management', 'update': 'management', 'cancel': 'management'}.get(out['action'], 'commentary')
    return out
