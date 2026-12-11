/* 只读取官方Web K当前渲染的文字和公开DOM属性，不读取登录存储。@author wuyc */
() => {
  if (location.origin !== 'https://web.telegram.org' || location.pathname !== '/k/') {
    throw new Error('仅支持Telegram官方Web K页面');
  }
  const messages = [];
  for (const bubble of document.querySelectorAll('.bubbles-date-group .bubble[data-mid][data-peer-id][data-timestamp]')) {
    if (bubble.classList.contains('is-date') || bubble.classList.contains('is-service')) continue;
    const message = bubble.querySelector('.message');
    if (!message) continue;
    const copy = message.cloneNode(true);
    // 引用、预览和时间不属于这条策略的正文，避免把引用的旧策略再次执行。@author wuyc
    copy.querySelectorAll('.time, .time-inner, .reply, .reply-message, .webpage, .reactions, .clearfix, button').forEach(el => el.remove());
    copy.querySelectorAll('img[alt]').forEach(el => el.replaceWith(document.createTextNode(el.alt)));
    copy.querySelectorAll('br').forEach(el => el.replaceWith(document.createTextNode('\n')));
    const text = copy.textContent.trim();
    if (!text) continue;
    messages.push({message_id: bubble.dataset.mid, peer: bubble.dataset.peerId,
      timestamp: Number(bubble.dataset.timestamp), text});
  }
  return messages;
}
