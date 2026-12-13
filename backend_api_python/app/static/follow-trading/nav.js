/* 将本仓库维护的工作台加入预编译Vue菜单，不修改上游bundle。@author wuyc */
(() => {
  'use strict';
  function addEntry() {
    const menu = document.querySelector('.ant-layout-sider .ant-menu') || document.querySelector('.ant-pro-sider-menu-sider .ant-menu');
    if (!menu || menu.querySelector('[data-follow-entry]')) return;
    const item = document.createElement('li');
    item.className = 'ant-menu-item'; item.setAttribute('role','menuitem'); item.dataset.followEntry = 'true';
    const link = document.createElement('a'); link.href = '/api/follow-trading/ui/';
    const icon = document.createElement('span'); icon.className = 'anticon'; icon.textContent = '↗';
    const label = document.createElement('span'); label.textContent = 'Telegram 跟单';
    link.append(icon,label); item.append(link); menu.append(item);
    const discovery = document.createElement('li'); discovery.className = 'ant-menu-item';
    discovery.setAttribute('role', 'menuitem');
    const entry = document.createElement('a'); entry.href = '/api/follow-trading/rational/';
    entry.textContent = '◈ 理性跟单'; discovery.append(entry); menu.append(discovery);
  }
  const observer = new MutationObserver(addEntry);
  observer.observe(document.documentElement,{childList:true,subtree:true}); addEntry();
})();
