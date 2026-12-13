/* 独立旧地址回到原站布局，嵌入内容沿用同源网站身份。@author wuyc */
(() => {
  'use strict';
  const routes = {
    '/api/settings/my-ai/ui/': '/system-config',
    '/api/follow-trading/ui/': '/telegram-follow',
    '/api/follow-trading/rational/': '/rational-follow',
    '/api/follow-trading/rational/home': '/rational-follow',
    '/api/follow-trading/rational/guide': '/rational-follow/guide',
    '/api/follow-trading/rational/dingtalk': '/rational-follow/dingtalk',
    '/api/follow-trading/discover/': '/binance-paper'
  };
  ['qv8','ay1','ay15','ly','xc','ah'].forEach(id => {routes['/api/follow-trading/rational/project/'+id]='/rational-follow/project/'+id;});
  const embedded = window.parent !== window;
  document.documentElement.classList.add('follow-light');
  if (embedded) document.documentElement.classList.add('follow-embedded');
  if (!embedded && !new URLSearchParams(location.search).has('embedded')) {
    location.replace('/#' + (routes[location.pathname] || '/telegram-follow'));
    return;
  }
  /** 内部页面切换交给父路由，外链保留原有新窗口行为。@author wuyc */
  document.addEventListener('click', e => {
    const anchor = e.target.closest('a[href]');
    if (!embedded || !anchor || e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || anchor.target === '_blank') return;
    // 项目按钮等待自身会员核验完成后再通知父路由。@author wuyc
    if (anchor.classList.contains('project-entry')) return;
    const url = new URL(anchor.href, location.href);
    if (url.origin !== location.origin) return;
    const path = routes[url.pathname];
    if (path) {
      e.preventDefault(); parent.postMessage({type: 'clearsignal:navigate', path}, location.origin);
    } else if (url.pathname === '/' && url.hash.startsWith('#/')) {
      e.preventDefault(); window.top.location.href = url.href;
    }
  });
})();
