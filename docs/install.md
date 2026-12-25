# 安装与部署教程（MoviePilot Relay Gateway）

本服务提供两套部署方式：**Docker Compose（推荐）** 与 **本地编译安装（venv + systemd）**。两套方式使用同一份 `app.py` 与 `.env` 变量，数据目录包含 `relay.db` 与 `master.key`，请妥善备份/保护。

## 1. 前置条件

- Linux 主机（Docker 方式需 Docker Engine + Compose v2；本地方式需 systemd 与 Python 3.8+（建议 3.11；部分系统需安装 python3-venv））。
- 一个可公网访问的 HTTPS 域名（如 `relay.example.com`）与反向代理（Nginx/Caddy）。
- 中心服务 Hub（必须）：Hub 地址、Gateway ID、Gateway Secret；小程序 AppID/AppSecret/订阅消息模板 ID 在 Hub 管理页配置，网关不需要也不允许填这些信息。
- 建议只让 Gateway 监听 `127.0.0.1`，公网入口由 Nginx 提供 HTTPS。

## 2. 方式一：Docker Compose（推荐）

```bash
git clone https://github.com/chendouzi111/moviepilot-relay-gateway.git
cd moviepilot-relay-gateway
cp .env.example .env
# 编辑 .env：至少设置 RELAY_PUBLIC_BASE_URL、RELAY_HUB_URL、RELAY_HUB_GATEWAY_ID、RELAY_HUB_GATEWAY_SECRET
# 小程序 AppID/AppSecret/模板 ID 只在 Hub 配置
docker compose up -d --build
docker compose ps
curl http://127.0.0.1:18787/api/relay/healthz
```

说明：

- `docker-compose.yml` 默认把宿主 `127.0.0.1:18787` 映射到容器 `8787`，并挂载 `${RELAY_DATA_DIR:-./data}:/data`。
- 容器内固定使用 `RELAY_DB=/data/relay.db`、`RELAY_MASTER_KEY_FILE=/data/master.key`。
- 修改 `.env` 后执行 `docker compose up -d`（必要时 `--build`）使配置生效。
- 查看日志：`docker compose logs -f relay-gateway`。
- 停止/删除：`docker compose down`；数据在 `./data`，删除前请确认。
- 若 18787 已被旧 Gateway 占用，在 `.env` 设置 `RELAY_PORT=18887`（或其它端口）后再启动。

### 2.1 Nginx HTTPS 反代示例

参考仓库根目录 `nginx-relay.conf`，重点：

- `/api/relay/connector/ws` 需要 WebSocket Upgrade；
- `/api/relay/rpc/` 需要关闭代理缓冲并设置长超时（流式返回）；
- TLS 证书可用 Let's Encrypt / 云厂商证书；
- 对外只暴露 443，18787 保持仅本机监听。

```nginx
server {
    listen 443 ssl http2;
    server_name relay.example.com;
    ssl_certificate     /etc/letsencrypt/live/relay.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/relay.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:18787;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 600s;
    }
    location /api/relay/rpc/ {
        proxy_pass http://127.0.0.1:18787;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_request_buffering off;
        proxy_read_timeout 600s;
    }
}
```

## 3. 方式二：本地编译安装（venv + systemd 进程守护）

### 3.1 安装

```bash
git clone https://github.com/chendouzi111/moviepilot-relay-gateway.git
cd moviepilot-relay-gateway
sudo scripts/install.sh
```

脚本执行内容：

1. 创建安装目录（默认 `/opt/moviepilot-relay-gateway`）并复制 `app.py`、依赖清单与 `scripts/`；
2. 创建系统运行用户（默认 `relay-gateway`）与数据目录（默认 `/var/lib/moviepilot-relay-gateway`）；
3. 创建 Python venv（默认 `$INSTALL_DIR/venv`）并安装 `requirements.txt` 依赖（本地编译安装）；
4. 生成配置文件（默认 `/etc/moviepilot-relay-gateway/relay-gateway.env`，已存在则保留）；
5. 安装 systemd 服务（默认 `moviepilot-relay-gateway.service`），开机自启并启动；
6. 启动后检查 `systemctl is-active`。

可覆盖路径/端口（便于隔离测试）：

```bash
sudo INSTALL_DIR=/opt/moviepilot-relay-gateway-test \
  CONFIG_DIR=/etc/moviepilot-relay-gateway-test \
  DATA_DIR=/var/lib/moviepilot-relay-gateway-test \
  SERVICE_NAME=moviepilot-relay-gateway-test \
  RUN_USER=relaygwtest RELAY_HOST=127.0.0.1 RELAY_PORT=18888 \
  scripts/install.sh
# 只安装不启动：追加 --no-start
```

安装后编辑 `/etc/moviepilot-relay-gateway/relay-gateway.env`（`RELAY_PUBLIC_BASE_URL`、Hub 地址/Gateway ID/Secret 等），再重启：

```bash
sudo scripts/daemon.sh restart
sudo scripts/daemon.sh status
curl http://127.0.0.1:18787/api/relay/healthz
```

### 3.2 脚本说明

| 脚本 | 说明 |
| --- | --- |
| `scripts/install.sh` | 本地安装；可用环境变量覆盖目录/服务名/运行用户/端口；`--no-start` 只安装不启动 |
| `scripts/uninstall.sh` | 停止并禁用 systemd 服务、删除服务文件与程序目录；`--purge` 同时删除配置/数据目录；`--remove-user` 删除运行用户 |
| `scripts/run.sh` | 前台运行脚本：加载 `RELAY_ENV_FILE`（默认 `/etc/.../relay-gateway.env`）后 `exec uvicorn`；systemd 的 `ExecStart` 也调用它 |
| `scripts/daemon.sh` | 进程守护管理：`start｜stop｜restart｜status｜logs｜enable｜disable`（`SERVICE_NAME` 可切换服务） |
| `scripts/relay-gateway.service.in` | systemd 服务模板，由 `install.sh` 替换 `@INSTALL_DIR@` 等占位符后安装到 `/etc/systemd/system/` |

`install.sh` 生成的 `relay-gateway.env` 关键项：

```env
RELAY_DB=/var/lib/moviepilot-relay-gateway/relay.db
RELAY_MASTER_KEY_FILE=/var/lib/moviepilot-relay-gateway/master.key
RELAY_HOST=127.0.0.1
RELAY_PORT=18787
RELAY_PUBLIC_BASE_URL=https://relay.example.com
RELAY_HUB_URL=https://relay.example.com/hub
RELAY_HUB_GATEWAY_ID=
RELAY_HUB_GATEWAY_SECRET=
```

### 3.3 卸载

```bash
# 默认：删除服务与程序目录，保留配置/数据
sudo scripts/uninstall.sh

# 彻底清理（包含配置、SQLite 数据库、master.key、运行用户）
sudo scripts/uninstall.sh --purge --remove-user
```

使用自定义目录/服务名时，卸载时传入相同环境变量：

```bash
sudo INSTALL_DIR=... CONFIG_DIR=... DATA_DIR=... SERVICE_NAME=... RUN_USER=... scripts/uninstall.sh --purge --remove-user
```

## 4. 首次配置与管理页

1. 启动后打开 `https://relay.example.com/admin`（本地调试可直接 `http://127.0.0.1:18787/admin`，此时可在 env 设置 `RELAY_COOKIE_SECURE=0`）。
2. 首次显示 setup：创建管理员账号密码（scrypt 哈希存 SQLite）；之后用登录页登录。
3. 管理页只配置 **Hub 地址 / Gateway ID / Gateway Secret（必须）**、Gateway 公开地址、站点授权与成员、审计日志；不再提供任何小程序 AppID/AppSecret/模板 ID 填写项。
4. 在插件侧（`AgentTrustRelayStd` 或 `AgentTrustRelay`）填写 `gateway_url=https://relay.example.com`（或开启互联网关版内嵌网关，不必用外部 Gateway）。

## 5. 升级

- Docker：`git pull` → `docker compose up -d --build`。
- 本地：`git pull` → 重新 `sudo scripts/install.sh`（会复用已有 venv/config/data，安装后重启服务）；或更新 `$INSTALL_DIR/app.py` 后 `scripts/daemon.sh restart`。

## 6. 故障排查

| 现象 | 排查 |
| --- | --- |
| 容器/服务启动失败 | `docker compose logs relay-gateway` 或 `journalctl -u moviepilot-relay-gateway -n 100`；检查端口是否被占用 |
| 访问 `/admin` 报错 | 反向代理 HTTPS/Cookie；本地 HTTP 调试把 `RELAY_COOKIE_SECURE=0` |
| 插件连接不上 | 检查 Gateway HTTPS 可达性、WebSocket `/api/relay/connector/ws` 反代 Upgrade、`/api/relay/healthz` |
| 推送失败 | 检查 Hub 地址/Gateway ID/Secret、Hub 中的小程序 AppID/AppSecret/模板 ID、用户订阅授权与额度 |
| 本地安装提示 systemd 不可用 | 本地方式要求 systemd；可用 Docker 方式（或手动 `scripts/run.sh` 前台运行） |
| 清理后还有数据 | 默认卸载保留配置/数据；使用 `--purge` 并确认数据目录 |

## 7. 安全建议

- 不要把 18787/8787 直接暴露公网；仅通过 HTTPS 反代。
- `.env`、`relay-gateway.env`、`data/`、`master.key` 权限限制为仅服务用户/管理员可读。
- 不在聊天、日志或 Git 中粘贴真实 AppSecret/密码；`.env.example` 仅使用占位符。
