# 日本、美国独立部署

两台服务器使用独立数据库、模拟账本及管理员密码。站点入口为服务器 IP 的 `8888` 端口；PostgreSQL、Redis、后端和 Codex 桥接只在 Compose 网络内访问。正式交易由服务端明确关闭。

部署文件为 `compose.remote.yml`，需要同目录私有 `.env`、`backend.env` 和 `init.sql`。账号、网关密钥、数据库密码、Telegram 会话及 Codex 授权数据不得提交 Git。

## 私有配置

`.env` 需包含 `RELEASE_TAG`、随机 `POSTGRES_PASSWORD`、`FRONTEND_PORT=8888`。镜像标签必须与实际加载的版本一致。

`backend.env` 需包含稳定随机 `SECRET_KEY`、独立 `ADMIN_USER` / `ADMIN_PASSWORD`、`SINGLE_USER_MODE=true`，以及本人授权使用的 AI 网关配置。不得照搬 Windows 虚拟网卡代理。首次部署使用空数据库，不复制本地历史交易。

## 运行与查看

本次目录采用 `/opt/quantdinger/releases/<版本>`，`/opt/quantdinger/current` 指向当前版本。镜像预先通过 Docker archive 导入，避免覆盖服务器现有应用。

```bash
cd /opt/quantdinger/current
docker compose ps
docker compose logs --tail 80 backend
```

停止或启动本项目：

```bash
docker compose stop
docker compose up -d --wait
```

只重启后端时，随后重启前端，刷新 Nginx 的后端地址缓存：

```bash
docker compose restart backend
docker compose restart frontend
```

不要执行 `down -v`，该参数会删除本项目的持久数据卷。不要操作其他 Compose 项目或更改既有数据库。

## 备份与回退

升级前分别备份 PostgreSQL、完整 backend_data 数据卷、私有环境配置、稳定 SECRET_KEY，以及 Codex 授权卷。SQLite 使用 WAL，必须使用在线 backup，或先停后端再备份完整目录。备份保存在私有目录，不上传 GitHub。

首次独立部署回退仅需在本项目目录运行 `docker compose stop`，保留所有数据卷；既有 new-api 等服务不受影响。后续版本回退应在迁移前确认数据库兼容性并保留原版本目录与镜像。

## 首次使用

通过 `http://服务器IP:8888/` 登录原网站，再访问 `/api/follow-trading/ui/`。管理员密码通过单独私有文件交付。远端使用独立 Telegram / Codex 会话，需要在网站中分别授权；本机客户端已登录不代表远端已授权。Telegram官方网页版接入无需申请API ID / API Hash；仅可选的开发应用接入方式需要这些参数。

模拟使用 OKX 实时报价，无需交易所密钥。部署验收来源明确标为“部署验收专用（非老师战绩）”，不能把验收交易当作信号老师的成绩。

## 官方网页版采集增量升级（2026年12月12日）

已在日本、美国新增第六个服务 `telegram-web`。仅网站8888对外，浏览器8092不发布到宿主机；后端通过只读共享认证卷调用固定动作。专用资料在 `quantdinger_telegram_web_profiles`，内部令牌在 `quantdinger_telegram_web_auth`。两者均不得上传Git。当前服务内每站最多登记2个网站用户的浏览器，限制在`FOLLOW_WEB_MAX_USERS`；并非2个老师频道。

固定基础镜像为 `mcr.microsoft.com/playwright/python:v1.66.0-noble`，Python包为Playwright1.66.0。服务仅使用镜像中自带Chromium，不依赖系统图形桌面、Telegram Desktop或浏览器扩展。

在完整项目源码根目录构建两个镜像；后端增量基线必须是已经具备跟单与邮件品牌功能的镜像：

```bash
docker build -t localhost/clearsignal-telegram-web:web-20261212-2 -f deploy/telegram-web/Dockerfile .
docker build --build-arg BACKEND_BASE=localhost/quantdinger-follow-backend:mail-brand-20261209-1 -t localhost/quantdinger-follow-backend:web-20261212-2 -f deploy/Dockerfile.brand-backend backend_api_python
python3 deploy/telegram-web/enable.py --compose /opt/quantdinger/current/compose.yml --backend-image localhost/quantdinger-follow-backend:web-20261212-2 --browser-image localhost/clearsignal-telegram-web:web-20261212-2
```

升级脚本将既有Compose解析为JSON格式的合法YAML，里面可能包含展开后的私有配置，权限设为600，不能提交Git。脚本保留数据库、SMTP、前端和Codex配置，先备份SQLite、PostgreSQL和私有配置，再替换后端并刷新前端缓存；不修改实盘开关。两站本次备份目录均为 `/opt/quantdinger/backups/web-20261211T165445Z`，目录名时间是UTC，对应北京时间12月12日00:54:45。

升级后检查：

```bash
cd /opt/quantdinger/current
docker compose ps
curl -fsS http://127.0.0.1:8888/api/health
```

然后进入网站“Telegram接入 → 本站 Telegram 网页版登录”，点启动按钮并用本人手机扫码，登录后按聊天名称绑定老师。公网HTTP下两步验证密码输入被界面禁止；需要密码时先使用HTTPS或本机SSH隧道，在隧道地址登录同一网站账号。详细编号截图见根目录操作手册15.18节。

日本已真实登录、读取三马哥12条与熬鹰10条历史消息且没有补开单；美国服务已运行，仍需本人扫码。真实新策略触发交易、跨自然日运行和实盘尚未验收。两站默认实盘仍关闭。

若需回退此增量版本，先停止浏览器服务，再恢复本次备份中的Compose；数据没有结构迁移，不要把旧数据库覆盖回去丢失升级后的新记录：

```bash
cd /opt/quantdinger/current
docker compose stop telegram-web
cp /opt/quantdinger/backups/web-20261211T165445Z/compose.yml compose.yml
chmod 600 compose.yml
docker compose up -d --no-deps backend
docker compose restart frontend
```

回退后专用登录资料卷仍保留，未撤销Telegram服务端设备授权；需要彻底退出时由本人在Telegram设备列表结束该设备会话。不要运行`down -v`。

### 同日修复版本与验证

当前两站后端和浏览器均使用上述 `web-20261212-2`。修复首档“挂47000”的遗漏，模拟计划能分别创建47000/48388两档，统一使用49000止损与45688/43888止盈。历史记录只产生新的展示预览，不迁移订单或补单；两站实际镜像均通过45项禁网隔离测试。

另修复Telegram搜索面板隐藏聊天列表引起的登录误判。日本浏览器恢复时实际触发1200m内存限制，已将本项目浏览器上限改为1800m；三位老师绑定后已恢复授权与消息采集。4GB主机仍应观察多用户、多频道时的内存，不将当前验证当作容量保证。日本新增鎏渊频道首批4条历史消息，来源订单0；美国尚需本人扫码。

本次修复备份位于：日本 `/opt/quantdinger/backups/parser-20261211T172017Z`，美国 `/opt/quantdinger/backups/parser-20261211T172020Z`。包括Compose、私有配置、SQLite在线备份、PostgreSQL，以及停止浏览器后复制的专用资料；均仅管理员可读。浏览器认证卷保留。后续备份现有登录时也必须先停止浏览器，再备份资料卷，备份完成后恢复启动。

若仅回退此修复，在现行Compose中将backend、telegram-web的image分别恢复为 `localhost/quantdinger-follow-backend:web-20261212-1` 和 `localhost/clearsignal-telegram-web:web-20261212-1`，核对差异后重建这两个服务并重启frontend。保留1800m内存配置、现有数据库和浏览器卷，勿直接用旧资料覆盖新消息或恢复旧账本。

### 动态消息分列版本（2026年12月12日）

最新后端镜像为 `localhost/quantdinger-follow-backend:columns-20261212-1`，仅更新跟单工作台静态页面；浏览器镜像仍为 `localhost/clearsignal-telegram-web:web-20261212-2`。动态消息按来源分列，列内按原始发送时间倒序，老师列按各自最新消息倒序排列，支持筛选和横向滚动。

可使用本仓库 `deploy/Dockerfile.brand-backend`，以已安装的 `web-20261212-2` 后端为基础构建上述新后端标签。修改现行Compose时只更新backend的image，通过 `docker compose config --quiet` 后执行 `docker compose up -d --no-deps backend`，健康检查通过后执行 `docker compose restart frontend` 以刷新上游地址。此版本无需停止、重建或重新扫码Telegram浏览器。

已完成的发布备份：日本 `/opt/quantdinger/backups/columns-20261211T174006Z`，美国 `/opt/quantdinger/backups/columns-20261211T174007Z`，目录时间为UTC；含私有Compose、配置、SQLite在线备份和PostgreSQL备份。只回退页面时将现行Compose的backend镜像恢复为 `localhost/quantdinger-follow-backend:web-20261212-2`，校验后重建backend并重启frontend，保留浏览器容器、现有账本与数据卷。

两站实际页面验证了来源分列、发送时间与列顺序、状态筛选、计划弹窗及手机横向滚动；日本另核对两档历史计划仍不可执行、自动刷新保留阅读位置。发布前后浏览器容器ID相同；3个页面文件哈希与本地一致。
