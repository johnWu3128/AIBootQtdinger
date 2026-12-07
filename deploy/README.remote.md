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

通过 `http://服务器IP:8888/` 登录原网站，再访问 `/api/follow-trading/ui/`。管理员密码通过单独私有文件交付。远端使用独立 Telegram / Codex 会话，需要在网站中分别授权；本机客户端已登录不代表远端已授权。Telegram 还需要本人应用 API ID / API Hash。

模拟使用 OKX 实时报价，无需交易所密钥。部署验收来源明确标为“部署验收专用（非老师战绩）”，不能把验收交易当作信号老师的成绩。
