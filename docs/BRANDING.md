# 澄策 · ClearSignal（本地预览方案）

中文名“澄策”，寓意把信号、策略和交易结果看清楚；英文名ClearSignal。标识采用青绿色圆角底、白色开放C形与浅绿色信号折线，不沿用原项目猫形图案。名称尚未做商标注册或冲突检索。

修改覆盖登录页、侧栏、加载页、头像、浏览器标题与图标、跟单工作台。移除原项目联系、支持与社交宣传入口；OKX、Telegram、Claude、Codex等真实接入服务的名称用于说明功能，保留。源代码LICENSE及必要的第三方声明保留。

品牌默认配置位于后端settings.py；Logo资源在app/static/follow-trading/brand-*.svg。预编译前端通过deploy/frontend/brand.js适配动态路由及主题切换，不改上游压缩包。已有部署的BRAND_*私有配置可覆盖默认值，升级时需同步核对。

本地预览入口：`http://127.0.0.1:8888/#/trading-bot`，跟单工作台：`http://127.0.0.1:8888/api/follow-trading/ui/`。已验证登录页、机器人页及跟单工作台显示新名称和标识，旧支持及社交入口不再显示。日本、美国按用户授权同步部署，实际完成情况记录在部署手册。

本地增量构建（已有311fac3镜像）：

```powershell
podman build --pull=never -f deploy/Dockerfile.brand-backend -t quantdinger-follow-backend:dev backend_api_python
podman build --pull=never --build-arg FRONTEND_BASE=localhost/quantdinger-follow-frontend:311fac3 -t quantdinger-follow-frontend:dev deploy/frontend
py -m podman_compose -f docker-compose.yml -f docker-compose.podman.yml -f docker-compose.follow.yml -f docker-compose.codex.yml up -d --no-build
```
