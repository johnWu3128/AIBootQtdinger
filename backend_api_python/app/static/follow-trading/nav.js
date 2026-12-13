/* 将跟单页面接入原Vue布局，保持同一侧栏、登录和页头。@author wuyc */
(() => {
  'use strict';
  const startPath = location.hash.slice(1);
  const pages = [
    ['/telegram-follow', 'TelegramFollow', 'Telegram 跟单', '/api/follow-trading/ui/'],
    ['/rational-follow', 'RationalFollow', '理性跟单', '/api/follow-trading/rational/'],
    ['/rational-follow/guide', 'RationalGuide', '频道导航', '/api/follow-trading/rational/guide'],
    ['/rational-follow/dingtalk', 'RationalDingtalk', '钉钉播报', '/api/follow-trading/rational/dingtalk'],
    ['/binance-paper', 'BinancePaper', '币安模拟', '/api/follow-trading/discover/'],
    ['/system-config', 'PersonalAISettings', '系统配置', '/api/settings/my-ai/ui/']
  ];
  ['qv8','ay1','ay15','ly','xc','ah'].forEach(id => pages.push(['/rational-follow/project/'+id, 'RationalProject'+id, '跟单项目详情', '/api/follow-trading/rational/project/'+id]));
  let router;
  let installed = false;
  const owned = path => pages.some(x => x[0] === path.split('?')[0]);

  /** 同源嵌入仅承载业务内容，主站布局始终由原Vue组件维护。@author wuyc */
  const view = {
    name: 'ClearSignalFollowView',
    computed: {
      frameUrl() {
        const page = pages.find(x => x[0] === this.$route.path);
        return page[3] + '?embedded=1' + (page[1] === 'BinancePaper' ? '#paper' : '');
      }
    },
    render(h) {
      return h('iframe', {key: this.frameUrl, class: 'clearsignal-follow-frame',
        attrs: {src: this.frameUrl, title: this.$route.meta.title, allow: 'clipboard-write'},
        style: {display: 'block', width: '100%', height: 'calc(100vh - 112px)', minHeight: '520px', border: '0', background: '#f0f2f5'}});
    }
  };

  /** 仅高亮本站新增菜单，不改变原菜单的数据与权限定义。@author wuyc */
  function highlight() {
    const menu = document.querySelector('.ant-layout-sider .ant-menu');
    if (!menu || !router) return;
    if (owned(router.currentRoute.path)) menu.querySelectorAll('.ant-menu-item-selected').forEach(el => el.classList.remove('ant-menu-item-selected'));
    menu.querySelectorAll('[data-follow-entry]').forEach(el => {
      const selected = el.dataset.followEntry === (['/telegram-follow','/system-config'].includes(router.currentRoute.path) ? router.currentRoute.path : '/rational-follow') && owned(router.currentRoute.path);
      el.classList.toggle('ant-menu-item-selected', selected);
      el.querySelector('a').setAttribute('aria-current', selected ? 'page' : 'false');
    });
  }

  /** 等待登录后的动态路由加载完成，再注册原布局的子页面。@author wuyc */
  function attach() {
    if (!router) {
      const el = [...document.querySelectorAll('#app, #app *')].find(x => x.__vue__ && x.__vue__.$router);
      router = el && el.__vue__.$router;
    }
    if (router && !installed && router.getRoutes().some(x => x.name === 'index')) {
      installed = true;
      pages.forEach(([path, name, title]) => router.addRoute('index', {path, name, component: view, meta: {title, keepAlive: false}}));
      router.afterEach(() => requestAnimationFrame(highlight));
      if (owned(startPath)) router.replace(startPath).catch(() => {});
    }
    const menu = document.querySelector('.ant-layout-sider .ant-menu');
    if (!menu) return;
    [...pages.slice(0, 2), pages.find(x => x[0] === '/system-config')].forEach(([path, , title], index) => {
      if (menu.querySelector(`[data-follow-entry="${path}"]`)) return;
      // 清理旧版仅用于跳转独立页面的菜单。@author wuyc
      menu.querySelectorAll('a[href="/api/follow-trading/ui/"],a[href="/api/follow-trading/rational/"]').forEach(a => a.closest('li').remove());
      const item = document.createElement('li');
      item.className = 'ant-menu-item'; item.setAttribute('role', 'menuitem'); item.dataset.followEntry = path;
      const link = document.createElement('a'); link.href = '/#' + path;
      const icon = document.createElement('span'); icon.className = 'anticon'; icon.textContent = index === 2 ? '⚙' : index ? '◈' : '↗';
      const label = document.createElement('span'); label.textContent = title;
      link.append(icon, label); item.append(link); menu.append(item);
      link.addEventListener('click', e => {
        if (!router || !installed || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
        e.preventDefault(); router.push(path).catch(() => {});
      });
    });
    highlight();
  }
  /** 只接受本页同源业务框架的固定路径，禁止任意地址导航。@author wuyc */
  window.addEventListener('message', e => {
    const frame = document.querySelector('.clearsignal-follow-frame');
    if (e.origin !== location.origin || !frame || e.source !== frame.contentWindow || e.data?.type !== 'clearsignal:navigate') return;
    if (owned(String(e.data.path || '')) && router) router.push(e.data.path).catch(() => {});
  });
  new MutationObserver(attach).observe(document.documentElement, {childList: true, subtree: true});
  setInterval(attach, 1000); attach();
})();
