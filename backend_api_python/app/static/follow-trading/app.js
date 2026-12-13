/* Telegram跟单工作台，界面仅使用经过转义的文本。@author wuyc */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const money = n => Number(n || 0).toLocaleString('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const qty = n => Number(n || 0).toLocaleString('zh-CN', {maximumFractionDigits: 8});
  const when = n => n ? new Date(n * 1000).toLocaleString('zh-CN', {hour12: false}) : '—';
  const pnl = n => `<span class="${n >= 0 ? 'positive' : 'negative'}">${n > 0 ? '+' : ''}${money(n)}</span>`;
  const statuses = {ready:'有效待执行',review:'待确认',ignored:'只观察',historical:'历史观察',executed:'已处理',pending:'待触发',filled:'已成交',cancelled:'已撤销',expired:'已过期',rejected:'已拒绝',submitting:'提交中',submitted:'已提交待核对',unknown:'结果待核对',partially_filled:'部分成交',needs_reconciliation:'需人工核对'};
  const actions = {open:'开仓',add:'加仓',reduce:'部分平仓',close:'全部平仓',cancel:'撤销挂单',update:'更新保护',snapshot:'持仓快照',ignore:'资讯 / 回顾'};
  let data = null, mode = 'paper', period = 'day', busy = false, formsReady = false, selectedSignal = null, dialogs = [], credentials = [], codexEnabledTouched = false;

  /** 读取原网站已有的登录令牌，不将令牌写入URL或日志。 */
  function token() {
    const raw = localStorage.getItem('Access-Token');
    if (!raw) return '';
    try { const parsed = JSON.parse(raw); return typeof parsed === 'string' ? parsed : parsed.value || parsed.token || ''; }
    catch { return raw; }
  }
  /** 所有业务接口都携带本人网站登录，并统一处理失败状态。 */
  async function api(path, payload, root = '/api/follow-trading') {
    const response = await fetch(root + path, {method: payload === undefined ? 'GET' : 'POST',
      headers: {'Authorization': 'Bearer ' + token(), ...(payload === undefined ? {} : {'Content-Type':'application/json'})},
      ...(payload === undefined ? {} : {body: JSON.stringify(payload)}), cache: 'no-store'});
    if (response.status === 401) { $('login-warning').classList.remove('hidden'); throw new Error('请先登录原网站'); }
    const result = await response.json();
    if (!response.ok || result.code !== 1) throw new Error(result.msg || '请求未完成');
    return result.data;
  }
  /** 短消息提醒；第三方错误经过后端过滤，不显示凭据。 */
  function toast(message, error = false) {
    $('toast').textContent = message; $('toast').className = error ? 'error' : '';
    clearTimeout(toast.timer); toast.timer = setTimeout(() => $('toast').classList.add('hidden'), 6500);
  }
  async function action(fn) { try { await fn(); } catch (e) { toast(e.message, true); } }
  function sourceName(id) { return data?.channels.find(c => c.id === id)?.title || id; }
  /** 按本人Telegram聊天窗口的名称筛选，保存时使用唯一ID。@author wuyc */
  function filterSourceDialogs() {
    const query = $('source-title').value.trim().toLocaleLowerCase();
    const matches = dialogs.filter(d => !query || d.title.toLocaleLowerCase().includes(query));
    $('source-entity').innerHTML = '<option value="">暂不绑定，仅添加来源名称</option>' + matches.map(d => `<option value="${esc(d.id)}">${esc(d.title)}（${esc(d.type || '聊天')} / ${esc(d.id)}）</option>`).join('');
    $('source-search-note').textContent = dialogs.length ? `找到 ${matches.length} 个名称匹配的窗口，请核对后选择。` : '尚未读取本人聊天；未授权时可先保存名称。';
  }
  $('add-source').addEventListener('click', () => { $('source-form').reset(); filterSourceDialogs(); $('source-dialog').showModal(); });
  $('source-title').addEventListener('input', filterSourceDialogs);
  $('source-search').addEventListener('click', () => action(async () => { dialogs = await api('/telegram/dialogs'); filterSourceDialogs(); formsReady = false; await refresh(); }));
  $('source-entity').addEventListener('change', () => { const selected = dialogs.find(d => d.id === $('source-entity').value); if (selected) $('source-title').value = selected.title; });
  $('source-form').addEventListener('submit', e => { e.preventDefault(); action(async () => {
    await api('/channels', {title: $('source-title').value, entity_id: $('source-entity').value, parser: $('source-parser').value, enabled: $('source-enabled').checked, auto_paper: $('source-paper').checked, auto_live: false});
    $('source-dialog').close(); formsReady = false; await refresh(); toast('监控来源已添加；可在 Telegram 接入中管理绑定和开关');
  }); });
  function badge(status) { return `<span class="badge ${['filled','executed','ready'].includes(status) ? 'good' : ['review','unknown','needs_reconciliation','rejected'].includes(status) ? 'warning' : ''}">${esc(statuses[status] || status)}</span>`; }
  function empty(title, description = '') { return `<div class="empty"><strong>${esc(title)}</strong>${esc(description)}</div>`; }
  function table(headers, rows, title) { return rows.length ? `<table><thead><tr>${headers.map(h => `<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>` : empty(title); }
  /** 切换工作台页面，保留当前模拟/正式账户选择。 */
  function tab(name) {
    document.querySelectorAll('#nav button').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
    document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.id === 'tab-' + name));
    $('page-title').textContent = document.querySelector(`[data-tab="${name}"]`)?.textContent.slice(1).trim() || '跟单工作台';
  }
  $('nav').addEventListener('click', e => { const button = e.target.closest('[data-tab]'); if (button) tab(button.dataset.tab); });
  $('mode').addEventListener('click', e => { const b = e.target.closest('[data-mode]'); if (!b) return; mode = b.dataset.mode; document.querySelectorAll('[data-mode]').forEach(x => x.classList.toggle('selected', x === b)); action(refresh); });
  $('period').addEventListener('click', e => { const b = e.target.closest('[data-period]'); if (!b) return; period = b.dataset.period; document.querySelectorAll('[data-period]').forEach(x => x.classList.toggle('selected', x === b)); action(refresh); });
  $('refresh').addEventListener('click', () => action(refresh));
  $('pause').addEventListener('click', () => action(async () => { await api('/settings', {paused: !data.settings.paused}); await refresh(); toast(data.settings.paused ? '已暂停新开仓，已有仓位保护仍运行' : '已恢复新消息跟单'); }));

  /** 自动刷新只更新业务数据，不覆盖用户正在编辑的配置。 */
  async function refresh() {
    if (busy) return;
    busy = true;
    try {
      data = await api(`/state?period=${period}&mode=${mode}`);
      render();
      $('connection').textContent = data.worker.last_tick && Date.now()/1000 - data.worker.last_tick < 45 ? '跟单服务运行中' : '服务心跳待检查';
      $('last-refresh').textContent = '更新于 ' + new Date().toLocaleTimeString('zh-CN', {hour12:false});
      $('worker-mini').textContent = data.worker.leader ? '● 跟单工作线程已连接' : '○ 等待监听进程';
    } finally { busy = false; }
  }
  function render() {
    const current = data.settings, wallets = data.wallets;
    const total = data.statistics.reduce((a,s) => ({closed:a.closed+s.closed,wins:a.wins+s.wins,losses:a.losses+s.losses,flat:a.flat+s.flat,lossPnl:a.lossPnl+s.loss_pnl,pnl:a.pnl+s.net_pnl}), {closed:0,wins:0,losses:0,flat:0,lossPnl:0,pnl:0});
    const metric = (label, value, sub) => `<div class="metric"><div class="label">${esc(label)}</div><div class="value">${value}</div><div class="sub">${esc(sub)}</div></div>`;
    $('metrics').innerHTML = metric(mode === 'paper' ? '模拟总权益 · USDT' : '分配资金权益 · USDT', wallets.length ? money(wallets.reduce((n,w)=>n+w.equity,0)) : '—', '各来源分别记账，不共享资金') +
      metric('已完成的完整交易', String(total.closed), '部分平仓不重复计数') + metric('已平仓净胜率', total.closed ? (total.wins/total.closed*100).toFixed(1)+'%' : '—', `盈利 ${total.wins} 笔 / 亏损 ${total.losses} 笔 / 保本 ${total.flat} 笔；共 ${total.closed} 笔`) +
      metric('已平仓净盈亏 · USDT', pnl(total.pnl), `累计净亏损 ${money(total.lossPnl)} USDT；亏损单全部计入胜率`);
    $('pause').textContent = current.paused ? '恢复新单' : '暂停新单';
    $('global-notice').textContent = current.paused ? '新开仓已暂停。已有模拟持仓的保护性止损和已有实盘订单核对继续运行。' : mode === 'paper' ?
      '本地模拟使用 OKX 实时报价，不会向交易所提交订单。每位信号来源单独分配本金、单独统计。' :
      '正式账户：只有服务器、实盘总开关及本频道开关全部开启才执行。提交成功不代表成交；交易所保护单或手工交易造成仓位不一致时停止跟随并提示核对。';
    $('global-notice').classList.toggle('danger', mode === 'live');
    $('sources').innerHTML = data.channels.map((c,i) => {
      const complete = data.statistics.filter(s=>s.source_id===c.id).reduce((a,s)=>({closed:a.closed+s.closed,wins:a.wins+s.wins,losses:a.losses+s.losses,flat:a.flat+s.flat}),{closed:0,wins:0,losses:0,flat:0});
      const recent = data.signals.filter(s=>s.source_id===c.id);
      const web = data.web_collector?.bindings.find(b=>b.source_id===c.id&&b.enabled), enabled=c.enabled||!!web;
      return `<article class="source-card"><div class="source-title"><div class="avatar">${esc(c.parser==='aoying'?'熬':'三')}</div><div><h3>${esc(c.title)}</h3><p class="hint">${web?'网页版聊天 '+esc(web.peer):c.entity_id?'频道ID '+esc(c.entity_id):'尚未绑定聊天'}</p></div><span class="badge source-status ${enabled?'good':''}">${web?'网页版已启用':c.enabled?'API监听中':'未启用监听'}</span></div><div class="source-meta"><span>待确认 <strong>${recent.filter(s=>signalStatus(s)==='review').length}</strong></span><span>完整平仓 <strong>${complete.closed}</strong></span><span>净胜率 <strong>${complete.closed?(complete.wins/complete.closed*100).toFixed(1)+'%':'—'}</strong></span><span>${(web?web.auto_paper:c.auto_paper)?'模拟自动跟随':'仅观察'}</span></div></article>`;
    }).join('');
    renderSignals(); renderPositions(); renderOrders(); renderStats(); renderTelegram(data.telegram); renderWebCollector();
    if (!formsReady) { fillForms(); formsReady = true; }
  }
  /** 消息按老师分列，以原始发送时间倒序显示；自动刷新保留历史阅读位置。@author wuyc */
  function renderSignals(preserveScroll = true) {
    const board = $('signals'), filter = $('signal-filter').value;
    const scrolls = new Map(preserveScroll ? [...board.querySelectorAll('[data-source-messages]')].map(el => [el.dataset.sourceMessages, el.scrollTop]) : []);
    const horizontal = preserveScroll ? board.scrollLeft : 0;
    const sentAt = signal => Number(signal.message_time) || 0;
    const sequence = signal => Number(String(signal.message_id || '').split(':').pop()) || 0;
    const groups = new Map(data.channels.map(c => [c.id, {id:c.id, title:c.title, signals:[]}]));
    for (const signal of data.signals) {
      if (!groups.has(signal.source_id)) groups.set(signal.source_id, {id:signal.source_id, title:sourceName(signal.source_id), signals:[]});
      if (filter === 'all' || signalStatus(signal) === filter) groups.get(signal.source_id).signals.push(signal);
    }
    const columns = [...groups.values()];
    for (const column of columns) column.signals.sort((a,b) => sentAt(b)-sentAt(a) || sequence(b)-sequence(a) || String(b.id).localeCompare(String(a.id)));
    const sanmaFirst = c => /三马/.test(c.title) || /(^|:)sanma$/.test(c.id);
    columns.sort((a,b) => Number(sanmaFirst(b))-Number(sanmaFirst(a)) || sentAt(b.signals[0] || {})-sentAt(a.signals[0] || {}) || a.title.localeCompare(b.title, 'zh-CN'));
    board.innerHTML = columns.length ? columns.map(column => `<section class="signal-column" aria-label="${esc(column.title)}的消息"><header class="signal-column-heading"><div class="signal-column-title"><h3>${esc(column.title)}</h3><span class="badge">${column.signals.length} 条</span></div><p>${column.signals.length ? '最新发送 '+esc(when(column.signals[0].message_time)) : '暂无符合筛选条件的消息'}</p></header><div class="signal-column-messages" data-source-messages="${esc(column.id)}" tabindex="0" aria-label="${esc(column.title)}的消息列表">${column.signals.length ? column.signals.map((s,i) => `<article class="signal-item" data-signal-id="${esc(s.id)}" data-message-time="${sentAt(s)}"><div><div class="signal-title">${i===0?'<span class="badge latest">本列最新</span>':''}${badge(signalStatus(s))}</div><div class="signal-time">发送于 ${esc(when(s.message_time))} · ${s.origin==='manual'?'手工验证':'Telegram'}</div><div class="signal-plan">${esc(signalPlan(s).symbol || '未指定标的')} ${signalPlan(s).side ? (signalPlan(s).side==='short'?'做空':'做多') : ''} · ${esc(actions[signalPlan(s).action])}${['reduce','add'].includes(signalPlan(s).action)?' '+qty(signalPlan(s).fraction*100)+'%':''}</div><div class="signal-text">${esc(s.text)}</div><div class="signal-reason">${esc(isObservation(s)?signalPlan(s).summary:s.reason)}</div>${signalMeaning(s)}${replayMessage(s)}</div><button class="button secondary" data-plan="${esc(s.id)}">${isObservation(s)?'查看说明':s.status==='review'?'查看并确认':'查看计划'}</button></article>`).join('') : empty('暂无消息', filter==='all'?'启用该来源后，新消息会显示在此列。':'可切换“全部消息”查看该老师的其他消息。')}</div>${replaySummary(column.id)}</section>`).join('') : empty('暂无监控来源', '先新增老师并绑定频道，新消息将按老师分别展示。');
    for (const el of board.querySelectorAll('[data-source-messages]')) el.scrollTop = scrolls.get(el.dataset.sourceMessages) || 0;
    board.scrollLeft = horizontal;
  }
  /** 当前语义预览独立于已有成交记录；确认和叙述不生成新交易。@author wuyc */
  function signalPlan(signal) { return signal.parsed_preview || signal.parsed; }
  /** 确认和叙述只展示，旧的待确认标记不再提供交易入口。@author wuyc */
  function isObservation(signal) { const p=signalPlan(signal); return p.action==='ignore'&&['confirmation','commentary'].includes(p.message_role); }
  /** 已发生的成交状态保留，尚未执行的说明消息显示为只观察。@author wuyc */
  function signalStatus(signal) { return isObservation(signal)&&['review','ready'].includes(signal.status)?'ignored':signal.status; }
  /** 明确显示消息作用及所关联原计划的发送时间。@author wuyc */
  function signalMeaning(signal) {
    const p = signalPlan(signal), label = {opening:'开仓指令', confirmation:'原计划确认 · 不交易', commentary:'行情叙述 · 不交易', management:'仓位管理指令'}[p.message_role];
    return label ? `<div class="replay-message"><strong>${esc(label)}</strong><p>${esc(p.summary)}</p>${p.context_message_time?`<p>关联原计划：${esc(when(p.context_message_time))}</p>`:''}</div>` : '';
  }
  $('signal-filter').addEventListener('change', () => data && renderSignals(false));
  /** 每列显示独立的历史回放账户汇总，未平仓和缺失消息不进入胜率。@author wuyc */
  function replaySummary(source) {
    const job = (data.replays || []).find(j => j.source_id === source), s = job?.summary;
    const state = {running:'后台回放中',completed:'回放已完成',failed:'回放失败'}[job?.status] || '尚未回放';
    return `<footer class="replay-summary"><div class="signal-column-title"><strong>历史模拟汇总</strong><span class="badge">${state}</span></div>${s ? `<div class="replay-numbers"><span>总胜率<strong>${s.closed ? Number(s.win_rate).toFixed(1)+'%' : '—'}</strong></span><span>已平仓净盈亏<strong>${pnl(s.net_pnl)}</strong></span></div><p>盈利 ${s.wins} / 亏损 ${s.losses} / 保本 ${s.flat} · 共 ${s.closed} 笔</p><p>未平 ${s.open} · 挂单 ${s.pending} · 排除 ${s.excluded} 条</p><p>回放截止 ${esc(when(job.result_end))}</p>` : '<p>按原始消息时间与 OKX 历史行情逐分钟回放。</p>'}${job?.status==='failed'?`<p class="negative">${esc(job.error)}</p>`:''}<button class="button secondary" data-replay="${esc(source)}">设置 / 查看逐笔回放</button><p class="hint">仅已采集消息；与实时模拟及实盘分账。${s?'未计资金费，历史表现不代表未来。':''}</p></footer>`;
  }
  function replayMessage(signal) {
    const job = (data.replays || []).find(j => j.source_id === signal.source_id);
    const row = job?.messages?.find(r => r.signal_id === signal.id);
    if (!row) return '';
    const labels = {observed:'无交易指令',excluded:'未纳入统计',waiting:'等待完整行情',pending:'已回放挂单',filled:'已回放成交',applied:'已回放后续动作',unfilled:'未成交'};
    return `<div class="replay-message"><strong>历史回放 · ${esc(labels[row.status] || row.status)}</strong><p>${esc(row.reason)}</p><button class="button secondary" data-replay="${esc(signal.source_id)}" data-replay-signal="${esc(signal.id)}">该消息的成交 / 盈亏</button></div>`;
  }
  let replaySource = null, replaySignal = null, replayDetail = null;
  /** 回放详情只展示服务器账本结果，价格与时间不接受浏览器改写。 */
  async function openReplay(source, signal = null) {
    replaySource = source; replaySignal = signal;
    $('replay-title').textContent = sourceName(source) + ' · 历史模拟回放';
    replayDetail = await api('/replays?source_id=' + encodeURIComponent(source));
    $('replay-days').value = replayDetail?.config.days || 7;
    $('replay-policy').value = replayDetail?.config.tp_policy || 'strict';
    $('replay-auto').checked = replayDetail?.config.auto_refresh !== false;
    renderReplayDetail();
    if (!$('replay-dialog').open) $('replay-dialog').showModal();
  }
  function renderReplayDetail() {
    const job = replayDetail, result = job?.result, s = result?.summary;
    $('run-replay').disabled = job?.status === 'running';
    $('run-replay').textContent = job?.status === 'running' ? '后台计算中…' : '按设置运行历史模拟';
    $('replay-status').textContent = !job ? '首次回放将使用当前跟单设置的本金、保证金上限、最大杠杆、手续费和滑点。' :
      job.status === 'running' ? '后台正在读取 OKX 历史分钟行情，可关闭本窗口，稍后刷新结果。下方若有结果，为上次完成的回放。' :
      job.status === 'failed' ? job.error : `完成于 ${when(job.completed_at)}；范围 ${when(result?.start || job.start)} 至 ${when(job.result_end)}。`;
    if (!result) { $('replay-results').innerHTML = empty('尚无完成的历史回放', '不会将历史消息补发到当前账户。'); return; }
    const messages = result.messages.filter(r=>!replaySignal || r.signal_id===replaySignal);
    const ids = new Set(messages.flatMap(r=>r.cycle_ids));
    const positions = [...result.cycles.map(c=>({...c,closed:true})), ...result.positions];
    const cycles = positions.filter(c=>!replaySignal || ids.has(c.id)).sort((a,b)=>b.opened_at-a.opened_at);
    $('replay-results').innerHTML = `<div class="notice">本金 ${money(result.settings.initial_balance)} USDT / 最大 ${qty(result.settings.max_leverage)} 倍 / 单次保证金上限 ${qty(result.settings.margin_pct)}% / 单边手续费 ${qty(result.settings.fee_rate*100)}% / 单边滑点 ${qty(result.settings.slippage*100)}%。</div><div class="replay-totals"><strong>总胜率 ${s.closed?Number(s.win_rate).toFixed(1)+'%':'—'}</strong><span>盈利 ${s.wins} / 亏损 ${s.losses} / 保本 ${s.flat}（完整平仓 ${s.closed} 笔）</span><span>已平仓净盈亏 ${pnl(s.net_pnl)} USDT</span><span>已平仓手续费 ${money(s.fees)} USDT · 未平浮盈亏 ${pnl(s.unrealized_pnl)} USDT</span></div><p class="hint">仅回放本网站已保存的消息，不代表频道完整历史。缺少头仓、歧义指令、消息编辑和行情缺口均不猜测；未平仓不计胜率。分钟K线触价模拟，不含资金费、真实盘口深度及交易所维持保证金规则。${replaySignal?'当前仅显示所选消息关联的交易；上方汇总仍为该老师全部回放结果。':''}</p><h3>逐笔交易与盈亏</h3>${cycles.length?cycles.map(c=>`<details class="replay-cycle"><summary>${esc(c.symbol)} · ${c.side==='short'?'空':'多'} · ${esc(when(c.opened_at))} · ${c.closed?({'win':'盈利','loss':'亏损','flat':'保本'}[c.outcome]):'尚未平仓'} · ${pnl(c.net_pnl)} USDT</summary><p>止损 ${money(c.stop_loss)} / 开仓均价 ${money(c.average)} / 累计手续费 ${money(c.fees)} / 同分钟路径歧义 ${c.ambiguous_bars} 次</p>${c.closed?'':`<p>剩余 ${qty(c.quantity)}，未平浮盈亏 ${pnl(c.unrealized_pnl)} USDT（不计胜率）</p>`}<p class="hint">${esc(c.assumptions.join('；'))}</p><div class="table-wrap">${table(['行情时间','动作','模拟成交价','数量','手续费','原因'],c.fills.map(f=>[esc(when(f.time)),f.action==='open'?'开仓':'平仓',money(f.price),qty(f.quantity),money(f.fee),esc(f.reason || '独立入场档位')]),'无成交')}</div></details>`).join(''):empty('没有符合条件的成交','查看下方每条消息的排除原因，或等待挂单触发。')}<h3>消息覆盖与未统计原因</h3>${table(['发送时间','回放处理','说明'],messages.sort((a,b)=>b.message_time-a.message_time).map(r=>[esc(when(r.message_time)),esc({observed:'观察',excluded:'排除',waiting:'等待',pending:'挂单',filled:'成交',applied:'已处理',unfilled:'未成交'}[r.status]||r.status),esc(r.reason)+(r.context_message_time?'<small>关联原计划：'+esc(when(r.context_message_time))+'</small>':'')+(r.entry_legs?.length?'<small>'+r.entry_legs.map(l=>esc(l.kind==='market'?'市价':money(l.price))+'：'+esc({pending:'待触发',filled:'已成交',cancelled:'已撤销',expired:'已过期',rejected:'已拒绝'}[l.status]||l.status)+(l.fill_price?' @ '+money(l.fill_price):'')).join(' / ')+'</small>':'')+(r.assumptions?.length?'<small>'+esc(r.assumptions.join('；'))+'</small>':'')]),'所选范围内没有已采集消息')}`;
  }
  $('signals').addEventListener('click', e => { const b=e.target.closest('[data-replay]'); if(b) action(()=>openReplay(b.dataset.replay, b.dataset.replaySignal || null)); });
  $('run-replay').addEventListener('click', () => action(async()=>{
    await api('/replays',{source_id:replaySource,days:Number($('replay-days').value),tp_policy:$('replay-policy').value,auto_refresh:$('replay-auto').checked});
    replayDetail=await api('/replays?source_id='+encodeURIComponent(replaySource)); renderReplayDetail(); await refresh(); toast('已启动独立历史回放，计算完成后显示逐笔结果');
  }));
  $('refresh-replay').addEventListener('click', () => action(async()=>{ replayDetail=await api('/replays?source_id='+encodeURIComponent(replaySource)); renderReplayDetail(); await refresh(); }));
  $('signals').addEventListener('click', e => { const b=e.target.closest('[data-plan]'); if(b) openPlan(b.dataset.plan); });
  function renderPositions() {
    $('wallets').innerHTML = data.wallets.length ? data.wallets.map(w=>`<article class="wallet"><h3>${esc(sourceName(w.source_id))}</h3><div class="wallet-balance">${money(w.equity)} <small class="muted">USDT</small></div><dl><dt>初始分配本金</dt><dd>${money(w.initial_balance)}</dd><dt>可用资金</dt><dd>${money(w.cash)}</dd><dt>已占用保证金</dt><dd>${money(w.used_margin)}</dd><dt>持仓浮动盈亏</dt><dd>${pnl(w.unrealized_pnl)}</dd><dt>累计手续费</dt><dd>${money(w.fees)}</dd></dl></article>`).join('') : empty('账户将在首次执行时创建', `每位来源初始分配 ${money(data.settings.initial_balance)} USDT。`);
    $('positions').innerHTML = table(['来源 / 合约','方向 / 杠杆','剩余数量','开仓均价','实时报价','浮动盈亏','保护止损','操作'], data.positions.map(p=>[
      `${esc(sourceName(p.source_id))}<small>${esc(p.symbol)}</small>`,`${p.side==='short'?'做空':'做多'} / ${qty(p.leverage)}倍`,qty(p.quantity),money(p.average),`${money(p.mark_price)}<small>${esc(p.quote_error || when(p.quote_time))}</small>`,pnl(p.unrealized_pnl || 0),money(p.stop_loss),
      `<div class="table-action"><button class="button secondary" data-close="${esc(p.id)}" data-fraction="0.5">平50%</button><button class="button danger" data-close="${esc(p.id)}" data-fraction="1">全部平仓</button></div>`]),'暂无持仓');
  }
  $('positions').addEventListener('click', e => { const b=e.target.closest('[data-close]'); if(!b)return; action(async()=>{ if(mode==='live'&&!window.confirm('将向OKX提交真实只减仓订单，确认继续？'))return; b.disabled=true; try{await api(`/positions/${b.dataset.close}/close`,{fraction:Number(b.dataset.fraction)});toast(mode==='paper'?'模拟平仓已完成':'实盘平仓已提交，请查看核对结果');await refresh();}finally{b.disabled=false;} }); });
  function renderOrders() {
    $('orders').innerHTML = table(['时间 / 来源','合约 / 方向','动作 / 类型','数量','限价 / 成交价','状态 / 原因','操作'],data.orders.map(o=>[
      `${esc(when(o.created_at))}<small>${esc(sourceName(o.source_id))}</small>`,`${esc(o.symbol)}<small>${o.side==='short'?'做空':'做多'}</small>`,`${esc(actions[o.action]||o.action)} / ${o.kind==='limit'?'限价':'市价'}`,qty(o.quantity||o.applied_quantity),`${o.price?money(o.price):'市价'} / ${o.fill_price?money(o.fill_price):'—'}`,`${badge(o.status)}<small>${esc(o.reason||'')}</small>`,['pending','submitted','partially_filled'].includes(o.status)?`<button class="button secondary" data-cancel-order="${esc(o.id)}">撤单</button>`:'—'
    ]),'暂无订单');
    $('fills').innerHTML = table(['平仓时间 / 来源','合约 / 方向','数量','均价 → 平仓价','毛盈亏','平仓手续费','本次净盈亏'],data.fills.map(f=>[
      `${esc(when(f.closed_at))}<small>${esc(sourceName(f.source_id))}</small>`,`${esc(f.symbol)} / ${f.side==='short'?'空':'多'}`,qty(f.quantity),`${money(f.entry_price)} → ${money(f.price)}`,pnl(f.gross_pnl),money(f.fee),pnl(f.net_pnl)
    ]),'暂无平仓成交');
  }
  $('orders').addEventListener('click',e=>{const b=e.target.closest('[data-cancel-order]');if(b)action(async()=>{await api(`/orders/${b.dataset.cancelOrder}/cancel`,{});toast('撤单请求已处理');await refresh();});});
  function renderStats() {
    $('stats-title').textContent = {day:'每日统计',week:'每周统计（周一开始）',month:'每月统计'}[period];
    $('stats-zone').textContent = `统计时区 ${data.settings.stats_timezone} / ${mode==='paper'?'本地模拟':'正式账户'}`;
    $('statistics').innerHTML = table(['来源','统计周期','完整平仓','盈利 / 亏损 / 保本','净胜率','净盈利合计','净亏损合计','净盈亏（含开平手续费）','手续费'],data.statistics.map(s=>[
      esc(sourceName(s.source_id)),esc(s.period),String(s.closed),`${s.wins} / ${s.losses} / ${s.flat}`,`${s.win_rate.toFixed(2)}%`,pnl(s.profit_pnl),pnl(s.loss_pnl),pnl(s.net_pnl),money(s.fees)
    ]),'暂无完整平仓，胜率暂不计算');
  }
  function renderTelegram(tg) {
    const names={not_configured:'未配置',disconnected:'未连接',waiting_qr:'等待扫码',password_required:'等待两步验证',authorized:'已授权',error:'连接待检查'};
    $('telegram-mini').textContent = browserInfo?.state==='authorized' ? 'Telegram 网页版已登录' : 'Telegram API '+(names[tg.state]||tg.state);
    $('telegram-state').textContent = names[tg.state]||tg.state;
    $('telegram-state').className = 'badge '+(tg.state==='authorized'?'good':'');
    $('tg-message').textContent = tg.message+(tg.account ? ' · '+(tg.account.display_name||tg.account.username) : '');
    $('telegram-configured').textContent = tg.configured?'已加密保存应用信息，原值不回显。':'尚未保存应用信息。';
    $('start-qr').disabled = !tg.configured || tg.state==='authorized';
    $('logout-tg').disabled = !tg.configured;
    $('password-form').classList.toggle('hidden',tg.state!=='password_required');
    if(tg.state!=='waiting_qr')$('qr-box').classList.add('hidden');
  }
  function credentialOptions(selected='') { return '<option value="">使用默认专用账户</option>'+credentials.map(c=>`<option value="${esc(c.id)}" ${String(c.id)===String(selected)?'selected':''}>${esc(c.name)}（${esc(c.id)}）</option>`).join(''); }
  /** 配置表仅在初次加载或成功保存后重填。 */
  function fillForms() {
    const form=$('settings-form');
    for(const [key,value] of Object.entries(data.settings)){const input=form.elements.namedItem(key);if(input){if(input.type==='checkbox')input.checked=value;else input.value=value;}}
    $('credential-id').innerHTML=credentialOptions(data.settings.credential_id);
    $('live-enabled').checked=data.settings.live_enabled;
    $('live-gate').textContent=data.live_allowed?'服务器已开放实盘能力，仍需总开关、专用凭据和频道开关。':'服务器尚未开放实盘。模拟观察完成后，在服务器.env启用FOLLOW_ALLOW_LIVE_TRADING，再进行专用子账户验证。';
    $('live-enabled').disabled=!data.live_allowed;
    $('ai-info').innerHTML=`<dt>接口</dt><dd>${esc(data.ai.base_url||'未配置')}</dd><dt>模型</dt><dd>${esc(data.ai.model||'未配置')}</dd><dt>密钥</dt><dd>${data.ai.configured?'已配置（不回显）':'未配置'}</dd>`;
    const route=data.ai.failover||{};
    // 管理员备用账号仅在管理员仍使用全站配置时显示。@author wuyc
    $('ai-route-badge').closest('.panel').classList.toggle('hidden', !data.ai.failover);
    $('ai-route-badge').textContent=route.active==='codex'?'Codex 备用中':'Claude 主用';
    $('ai-route-state').textContent=`自动备用${route.enabled?'已启用':'已关闭'}。${route.active==='codex'?`每${route.probe_seconds}秒检测Claude，连续成功${route.recovery_successes}/${route.recovery_required}次后切回。`:'Claude可用时优先使用主模型。'}${route.last_failure||''}${route.last_codex_error||''}`;
    if(!codexEnabledTouched)$('codex-enabled').checked=!!route.enabled;
    $('channel-forms').innerHTML=data.channels.map(c=>`<form class="channel-form" data-channel="${esc(c.id)}"><h3>${esc(c.title)}</h3><div class="form-grid"><label>显示名称<input name="title" maxlength="160" value="${esc(c.title)}" required></label><label>解析方式<select name="parser">${[['auto','自动识别'],['aoying','熬鹰实盘变动'],['sanma','通用中文策略']].map(([v,t])=>`<option value="${v}" ${c.parser===v?'selected':''}>${t}</option>`).join('')}</select></label><label>绑定本人聊天<select name="entity_id" ${c.entity_id?'disabled':''}><option value="">${c.entity_id?'当前ID '+esc(c.entity_id):'请先读取聊天列表'}</option>${dialogs.map(d=>`<option value="${esc(d.id)}" ${String(d.id)===String(c.entity_id)?'selected':''}>${esc(d.title)}（${esc(d.id)}）</option>`).join('')}</select></label><label>实盘专用账户<select name="credential_id">${credentialOptions(c.credential_id)}</select></label></div><div class="channel-options"><label class="check"><input type="checkbox" name="enabled" ${c.enabled?'checked':''}>API方式监听新消息</label><label class="check"><input type="checkbox" name="auto_paper" ${c.auto_paper?'checked':''}>自动模拟跟单</label><label class="check"><input type="checkbox" name="auto_live" ${c.auto_live?'checked':''} ${!data.live_allowed?'disabled':''}>自动实盘跟单</label></div><button class="button secondary" type="submit">保存此来源</button><p class="hint">${c.last_poll?'最近读取 '+esc(when(c.last_poll)):'绑定并启用后开始接收新消息。'}</p></form>`).join('');
    $('message-source').innerHTML=data.channels.map(c=>`<option value="${esc(c.id)}">${esc(c.title)}</option>`).join('');
  }
  $('settings-form').addEventListener('submit',e=>{e.preventDefault();action(async()=>{const out={};for(const el of e.currentTarget.elements){if(el.name)out[el.name]=el.type==='checkbox'?el.checked:el.name==='stats_timezone'?el.value:Number(el.value);}await api('/settings',out);formsReady=false;await refresh();toast('模拟与风控设置已保存，已有本金和历史未改写');});});
  $('live-form').addEventListener('submit',e=>{e.preventDefault();action(async()=>{await api('/settings',{live_enabled:$('live-enabled').checked,credential_id:$('credential-id').value||null});formsReady=false;await refresh();toast('实盘配置已保存');});});
  $('channel-forms').addEventListener('submit',e=>{e.preventDefault();const form=e.target;action(async()=>{const channel=data.channels.find(c=>c.id===form.dataset.channel);await api('/channels',{id:channel.id,title:form.elements.title.value,parser:form.elements.parser.value,entity_id:form.elements.entity_id.value||channel.entity_id,credential_id:form.elements.credential_id.value||null,enabled:form.elements.enabled.checked,auto_paper:form.elements.auto_paper.checked,auto_live:form.elements.auto_live.checked});formsReady=false;await refresh();toast('频道设置已保存');});});
  $('telegram-form').addEventListener('submit',e=>{e.preventDefault();action(async()=>{const result=await api('/telegram/config',{api_id:$('api-id').value,api_hash:$('api-hash').value});$('api-id').value='';$('api-hash').value='';renderTelegram(result);toast('Telegram应用信息已加密保存');});});
  $('start-qr').addEventListener('click',()=>action(async()=>{const result=await api('/telegram/qr',{});renderTelegram(result);if(result.qr_image?.startsWith('data:image/svg+xml;base64,')){const img=document.createElement('img');img.src=result.qr_image;img.alt='Telegram一次性登录二维码';$('qr-box').replaceChildren(img);$('qr-box').classList.remove('hidden');}}));
  $('logout-tg').addEventListener('click',()=>action(async()=>{if(!window.confirm('退出本网站的Telegram会话并停止频道监听？'))return;renderTelegram(await api('/telegram/logout',{}));formsReady=false;await refresh();toast('网站会话已退出');}));
  $('password-form').addEventListener('submit',e=>{e.preventDefault();action(async()=>{const password=$('tg-password').value;$('tg-password').value='';renderTelegram(await api('/telegram/password',{password}));});});
  $('load-dialogs').addEventListener('click',()=>action(async()=>{dialogs=await api('/telegram/dialogs');formsReady=false;await refresh();toast(`已读取 ${dialogs.length} 个本人频道/群组`);}));
  $('test-ai').addEventListener('click',()=>action(async()=>{$('test-ai').disabled=true;$('ai-result').textContent='正在进行真实模型调用…';try{const result=await api('/test',{},'/api/settings/my-ai');$('ai-result').textContent=`当前账号模型连接成功 · ${result.model}`;await refresh();}finally{$('test-ai').disabled=false;}}));
  $('open-message').addEventListener('click',()=>{$('message-dialog').showModal();});
  $('web-paste').addEventListener('click',()=>{$('message-dialog').showModal();});
  let browserActive = false, browserBusy = false, browserInfo = null;
  /** 只读取本人本站浏览器的二维码状态，登录完成立即清除图像。@author wuyc */
  async function refreshBrowser() {
    if (browserBusy || !token()) return;
    browserBusy = true;
    try {
      const info = await api('/web-browser');
      browserInfo = info;
      browserActive = !['unavailable','idle','paused','error'].includes(info.state);
      $('browser-state').textContent = info.message + (info.last_seen ? ' · 最近采集 ' + when(info.last_seen) : '');
      const qr = typeof info.qr_image === 'string' && info.qr_image.startsWith('data:image/png;base64,') && info.state === 'waiting_qr';
      $('browser-qr').classList.toggle('hidden', !qr);
      if(qr)$('browser-qr').src=info.qr_image;else $('browser-qr').removeAttribute('src');
      $('browser-password-form').classList.toggle('hidden', info.state !== 'password');
    } finally { browserBusy = false; }
  }
  for (const command of ['start','pause','clear']) $('browser-'+command).addEventListener('click',()=>action(async()=>{
    if(command==='clear'&&!window.confirm('停止采集并清除当前网站账号在本站的Telegram登录？已有交易保护继续。'))return;
    await api('/web-browser',{command}); await refreshBrowser();
    toast(command==='start'?'正在启动，请稍候扫描二维码':'操作已提交');
  }));
  $('browser-refresh').addEventListener('click',()=>action(refreshBrowser));
  $('browser-search').addEventListener('click',()=>action(async()=>{await api('/web-browser',{command:'search',title:$('browser-search-title').value});toast('已搜索，稍后可在下方按聊天名称选择');}));
  $('browser-password-form').addEventListener('submit',e=>{e.preventDefault();action(async()=>{
    if(location.protocol!=='https:'&&!['localhost','127.0.0.1','[::1]'].includes(location.hostname))throw new Error('请使用HTTPS或SSH本机隧道后输入两步验证密码');
    const password=$('browser-password').value;$('browser-password').value='';
    await api('/web-browser',{command:'password',password}); await refreshBrowser();
  });});
  setInterval(()=>{if(browserActive||$('tab-telegram').classList.contains('active'))refreshBrowser().catch(e=>{$('browser-state').textContent=e.message;});},5000);
  action(refreshBrowser);
  let webPairToken = '';
  /** 采集配置仅暂存在本页内存，刷新后不再回显。@author wuyc */
  function renderWebCollector() {
    const info = data.web_collector || {}, bindings = info.bindings || [];
    const connected = info.last_seen && Date.now()/1000-info.last_seen < 30;
    $('web-collector-state').textContent = !info.paired ? '尚未配对或授权已过期。' : `采集授权有效至 ${when(info.expires_at)} · ${connected?'采集器最近已联系网站':'采集器未连接或已中断'} · 最近联系 ${when(info.last_seen)} · 最近收到消息 ${when(info.last_message)}（联系网站不代表Telegram已登录）`;
    const source = $('web-source').value;
    if ([...$('web-source').options].map(o=>o.value).join('|') !== data.channels.map(c=>c.id).join('|')) {
      $('web-source').innerHTML=data.channels.map(c=>`<option value="${esc(c.id)}">${esc(c.title)}</option>`).join('');
      if(data.channels.some(c=>c.id===source))$('web-source').value=source;
      $('web-source').dispatchEvent(new Event('change'));
    }
    $('web-bindings').innerHTML=table(['来源','采集位置','网页版聊天地址','采集','模拟跟单'],bindings.map(b=>[esc(sourceName(b.source_id)),b.transport==='server'?'本站浏览器':'本机采集器',esc(b.url),b.enabled?'启用':'关闭',b.auto_paper?'自动模拟':'只观察']),'尚未绑定网页版频道');
    const observed=info.dialogs||[], signature=JSON.stringify(observed);
    if($('web-dialogs').dataset.signature!==signature){
      const selected=$('web-dialogs').value;
      $('web-dialogs').innerHTML='<option value="">请选择已读取到的 Telegram 聊天</option>'+observed.map(d=>`<option value="${esc(d.peer)}">${esc(d.title)}（${esc(d.peer)}）</option>`).join('');
      if(observed.some(d=>d.peer===selected))$('web-dialogs').value=selected;
      $('web-dialogs').dataset.signature=signature;
    }
  }
  $('web-dialogs').addEventListener('change',()=>{const dialog=data.web_collector?.dialogs.find(d=>d.peer===$('web-dialogs').value);if(dialog)$('web-url').value=dialog.url;});
  $('web-source').addEventListener('change',()=>{const b=data.web_collector?.bindings.find(b=>b.source_id===$('web-source').value);$('web-url').value=b?.url||'';$('web-transport').value=b?.transport||'server';$('web-enabled').checked=!!b?.enabled;$('web-paper').checked=!!b?.auto_paper;});
  $('web-pair').addEventListener('click',()=>action(async()=>{if(data.web_collector?.paired&&!window.confirm('重新生成将使正在运行的采集器旧配置立即失效，是否继续？'))return;const result=await api('/web-collector',{});webPairToken=result.token;$('web-download').disabled=false;$('web-pair-note').textContent='配置已生成，仅在本页临时保存。请下载后妥善保管，不要上传Git或发到聊天中。';await refresh();}));
  $('web-download').addEventListener('click',()=>{if(!webPairToken)return;const blob=new Blob([JSON.stringify({server:location.origin,token:webPairToken},null,2)],{type:'application/json'});const url=URL.createObjectURL(blob);const link=document.createElement('a');link.href=url;link.download='collector.private.json';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
  $('web-revoke').addEventListener('click',()=>action(async()=>{if(!window.confirm('撤销后当前采集器将停止接收，已有订单保护继续，是否继续？'))return;const response=await fetch('/api/follow-trading/web-collector',{method:'DELETE',headers:{Authorization:'Bearer '+token()}});const result=await response.json();if(!response.ok||result.code!==1)throw new Error(result.msg||'撤销失败');webPairToken='';$('web-download').disabled=true;await refresh();toast('采集授权已撤销');}));
  $('web-bind-form').addEventListener('submit',e=>{e.preventDefault();action(async()=>{await api('/web-collector/bind',{source_id:$('web-source').value,transport:$('web-transport').value,url:$('web-url').value.trim(),enabled:$('web-enabled').checked,auto_paper:$('web-paper').checked});await refresh();toast('网页版来源绑定已保存；首次可见消息只观察');});});
  $('simulate-message').addEventListener('change',()=>{$('save-message').textContent=$('simulate-message').checked?'保存新消息并进行本地模拟':'保存为观察消息';});
  const samples={aoying:'【熬鹰币安实盘】\n加仓：BTCUSDT 永续 · 做空\n【加仓量】29.3 BTC\n【原仓位】88.962 BTC → 【现仓位】118.26 BTC\n【本次加仓均价】48,562.07 USDT\n【加仓后持仓均价】48,516.87 USDT\n当前持仓·2个\nBTCUSDT·空\n【持仓量】118.26 BTC ·【持仓均价】48,516.87 USDT\nXAUUSDT·空\n【持仓量】1,650.94 XAU ·【持仓均价】3,774.70 USDT',sanma:'撤掉所有挂单包括，做空分批比特币进场。\nBTC 做空（策略8连胜了）仓位思路强平控制在65000及以上\n47800附近市价进 100倍 2%保证金\n再挂49588 100倍 3%保证金\n第一止盈（睡觉挂46188全止盈或者46888操作平一波）短线盯盘的止盈70%移动保本\n第二止盈45288\n第三止盈44188\n止损51000',reduce:'ETH在1500提前布局做空单，目前利润180%，止盈50%仓位利润。 #ETH'};
  $('sample').addEventListener('change',()=>action(async()=>{const value=$('sample').value;if(value==='fresh'){const q=await api('/quote?symbol=BTC-USDT-SWAP');const c=data.channels.find(c=>c.id===$('message-source').value);$('message-text').value=c.parser==='aoying'?`开仓：BTCUSDT 永续 · 做空\n【开仓量】1 BTC\n【本次开仓均价】${q.last} USDT`:`BTC 做空\n市价进场 ${q.last} 5倍 2%保证金\n止损 ${(q.last*1.03).toFixed(2)}`;toast('已使用真实OKX价生成新消息；仍需主动勾选模拟开关');}else if(samples[value]){const c=data.channels.find(c=>c.parser===(value==='aoying'?'aoying':'sanma'));if(c)$('message-source').value=c.id;$('message-text').value=samples[value];$('simulate-message').checked=false;$('save-message').textContent='保存为观察消息';}}));
  $('preview-message').addEventListener('click',()=>action(async()=>{const c=data.channels.find(c=>c.id===$('message-source').value);const p=await api('/preview',{text:$('message-text').value,parser:c.parser});$('message-preview').textContent=`${p.symbol||'未指定标的'} · ${actions[p.action]} · ${p.side==='short'?'做空':p.side==='long'?'做多':'未指定方向'}\n${p.review_reasons.join('；')||'结构明确（实际执行仍校验行情和已有持仓）'}\n入场 ${p.legs.length} 档，止盈 ${p.take_profits.length} 档，止损 ${p.stop_loss||'使用全局默认保护距离'}`;}));
  $('save-message').addEventListener('click',()=>action(async()=>{const result=await api('/messages',{source_id:$('message-source').value,text:$('message-text').value,simulate:$('simulate-message').checked});$('message-dialog').close();await refresh();toast(result.reason);if(result.status==='review')openPlan(result.id);}));

  /** 展示分批入场与共享保护条件；历史预览不会改动原订单。@author wuyc */
  function openPlan(id) {
    selectedSignal=data.signals.find(s=>s.id===id);if(!selectedSignal)return;
    const s=selectedSignal;
    if(isObservation(s)){
      const meaning=signalPlan(s);
      $('meaning-summary').textContent=meaning.summary;
      $('meaning-context').textContent=meaning.context_message_time?'关联原计划：'+when(meaning.context_message_time):'未找到更早的对应开仓计划；此消息仍只作说明。';
      $('meaning-raw').textContent=s.text;
      $('meaning-dialog').showModal();return;
    }
    const p=s.approved_plan||s.parsed_preview||s.parsed;
    $('plan-reason').textContent=s.reason+(s.parsed_preview?'；已按最新规则重新解析，仅供核对':'');
    $('plan-raw').textContent=s.text;
    $('plan-action').value=Object.hasOwn(actions,p.action)&&!['snapshot','ignore'].includes(p.action)?p.action:'open';
    $('plan-symbol').value=p.symbol||'';$('plan-side').value=p.side||'short';$('plan-fraction').value=p.fraction||1;
    $('plan-stop').value=p.stop_loss||'';$('plan-cancel').checked=!!p.cancel_pending;
    $('plan-legs').innerHTML=(p.legs.length?p.legs:[{kind:'market',price:null,margin_pct:null,leverage:null}]).map((l,i)=>`<div class="leg-row"><label>第${i+1}档 · 类型<select data-leg-kind><option value="market" ${l.kind==='market'?'selected':''}>市价</option><option value="limit" ${l.kind==='limit'?'selected':''}>限价</option></select></label><label>参考 / 限价<input data-leg-price type="number" step="any" value="${esc(l.price||'')}"></label><label>保证金占比（%）<input data-leg-margin type="number" step="any" value="${esc(l.margin_pct||data.settings.margin_pct)}"></label><label>杠杆<input data-leg-leverage type="number" step="any" value="${esc(l.leverage||data.settings.max_leverage)}"></label></div>`).join('');
    $('plan-targets').innerHTML=p.take_profits.length?p.take_profits.map(t=>`<div class="target-row"><label>目标价格<input data-target-price type="number" step="any" value="${esc(t.price)}"></label><label>按剩余仓位平仓比例（0~1）<input data-target-fraction type="number" min="0.000001" max="1" step="0.01" value="${esc(t.fraction||'')}" placeholder="必须确认比例"></label></div>`).join(''):'<p class="hint">没有指定止盈档位，后续明确的平仓消息或手动平仓仍可关闭持仓。</p>';
    const executable=!s.historical&&!['ignored','historical'].includes(s.status)&&Date.now()/1000-s.message_time<=data.settings.signal_ttl_seconds;
    const webLiveBlocked=s.origin==='telegram_web'&&mode==='live';
    $('approve-plan').disabled=!executable||webLiveBlocked;$('approve-plan').textContent=mode==='paper'?'确认参数并模拟执行':'确认参数并提交真实交易';
    $('plan-mode').textContent=webLiveBlocked?'网页版消息仅支持模拟，请切换到本地模拟。':executable?(mode==='paper'?'当前：本地模拟，不会提交真实订单':'当前：正式账户，提交后需核对成交'):'此消息仅供观察或已过期，不能补开旧单';
    $('plan-dialog').showModal();
  }
  $('approve-plan').addEventListener('click',()=>action(async()=>{if(mode==='live'&&!window.confirm('将按当前表单参数提交真实交易，确认继续？'))return;const rows=[...$('plan-legs').querySelectorAll('.leg-row')];const targets=[...$('plan-targets').querySelectorAll('.target-row')];const p={action:$('plan-action').value,symbol:$('plan-symbol').value.trim(),side:$('plan-side').value,fraction:Number($('plan-fraction').value),stop_loss:Number($('plan-stop').value)||null,cancel_pending:$('plan-cancel').checked,legs:rows.map(r=>({kind:r.querySelector('[data-leg-kind]').value,price:Number(r.querySelector('[data-leg-price]').value)||null,margin_pct:Number(r.querySelector('[data-leg-margin]').value)||null,leverage:Number(r.querySelector('[data-leg-leverage]').value)||null})),take_profits:targets.map(r=>({price:Number(r.querySelector('[data-target-price]').value),fraction:Number(r.querySelector('[data-target-fraction]').value)}))};const result=await api(`/signals/${selectedSignal.id}/approve`,{mode,plan:p});$('plan-dialog').close();await refresh();toast(result.reason);}));

  /** 设备码只在管理员主动授权时展示，不存入浏览器持久化。@author wuyc */
  function renderCodex(account){
    $('codex-account').textContent=account.logged_in||account.state==='authorized'?'Codex账号已授权，可用作备用':({starting:'正在获取官方设备码…',waiting:'等待在OpenAI官方页面完成授权',failed:'授权未完成，可重新发起登录',idle:'备用账号尚未登录'}[account.state]||'备用账号尚未登录');
    const waiting=account.state==='waiting'&&account.user_code&&account.verification_url==='https://auth.openai.com/codex/device';
    $('codex-auth').classList.toggle('hidden',!waiting);
    $('codex-device-code').textContent=waiting?account.user_code:'';
    if(waiting)$('codex-auth-link').href=account.verification_url;
  }
  let codexPolling=null;
  async function codexStatus(){const result=await api('/ai/codex/status');renderCodex(result.account);if(result.account.logged_in&&codexPolling){clearInterval(codexPolling);codexPolling=null;}return result;}
  $('codex-status').addEventListener('click',()=>action(codexStatus));
  $('codex-login').addEventListener('click',()=>action(async()=>{renderCodex(await api('/ai/codex/login',{}));if(!codexPolling)codexPolling=setInterval(()=>{codexStatus().catch(()=>{});},3000);await codexStatus();}));
  $('codex-enabled').addEventListener('change',()=>{codexEnabledTouched=true;});
  $('codex-save').addEventListener('click',()=>action(async()=>{await api('/ai/codex/configure',{enabled:$('codex-enabled').checked});codexEnabledTouched=false;await refresh();toast('备用开关已保存');}));
  $('codex-test').addEventListener('click',()=>action(async()=>{$('codex-result').textContent='正在单独调用Codex备用通道…';try{const result=await api('/ai/codex/test',{});$('codex-result').textContent=result.answer.slice(0,300);}catch(e){$('codex-result').textContent=e.message;throw e;}}));
  $('codex-logout').addEventListener('click',()=>action(async()=>{if(!window.confirm('退出本网站的Codex备用账号？'))return;renderCodex(await api('/ai/codex/logout',{}));if(codexPolling){clearInterval(codexPolling);codexPolling=null;}}));
  action(async()=>{await refresh();try{const list=await api('/list',undefined,'/api/credentials');credentials=(list.items||[]).filter(c=>c.exchange_id==='okx'&&!c.enable_demo_trading);formsReady=false;await refresh();}catch{/* 缺少凭据不影响本地模拟。 */}});
  setInterval(()=>{if(token())refresh().catch(e=>{$('connection').textContent=e.message;});},5000);
})();
