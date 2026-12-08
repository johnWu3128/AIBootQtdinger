/* 替换预编译前端遗留品牌资源，适配异步路由与主题切换。@author wuyc */
(() => {
  'use strict';
  const base = '/api/follow-trading/assets/';
  function refreshBrand() {
    const title = document.title.replace(/Quant\s*Dinger/gi, '澄策 ClearSignal');
    if (document.title !== title) document.title = title;
    document.querySelectorAll('img').forEach(img => {
      const src = img.getAttribute('src') || '';
      if (/\/brand-(logo|mark)\.svg/.test(src)) return;
      if (/\/(?:assets\/)?(?:s?logo[^/]*\.png|avatar2\.jpg)(?:\?|$)/i.test(src)) {
        img.src = base + (/slogo|avatar2/.test(src) ? 'brand-mark.svg' : 'brand-logo.svg');
        img.alt = '澄策 ClearSignal';
      }
    });
    document.querySelectorAll('.custom-menu-footer .footer-section').forEach(el => {
      if (el.querySelector('.social-icon') || /联系我们|获取支持|社交账户|Contact Us|Get Support|Social Accounts/.test(el.textContent)) el.hidden = true;
    });
    document.querySelectorAll('link[rel*="icon"]').forEach(el => {
      if (!el.href.endsWith('brand-mark.svg')) el.href = base + 'brand-mark.svg';
    });
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) if (!/SCRIPT|STYLE|TEXTAREA/.test(walker.currentNode.parentElement.tagName) && /Quant\s*Dinger/i.test(walker.currentNode.nodeValue)) nodes.push(walker.currentNode);
    nodes.forEach(n => { n.nodeValue = n.nodeValue.replace(/Quant\s*Dinger/gi, '澄策 ClearSignal'); });
  }
  let pending = false;
  new MutationObserver(() => {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => { pending = false; refreshBrand(); });
  }).observe(document.documentElement, {childList:true, subtree:true, characterData:true, attributes:true, attributeFilter:['src']});
  refreshBrand();
})();
