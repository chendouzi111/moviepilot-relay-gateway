# MoviePilot Relay Gateway · 微信互联网关服务

<p align="center">独立部署的共享中转网关：为「MP小程序公共版」与 MoviePilot「微信互联标准版 / 微信互联网关版」插件提供端到端加密盲中转、扫码配对、登录换 uid、订阅消息推送；小程序信息统一由中心服务 Hub（必须）管理。</p>

## 功能

- **端到端加密盲中转**：小程序请求经 X25519 + XSalsa20-Poly1305 加密；Gateway 只转发密文，看不到 MoviePilot 密码、JWT、聊天与通知明文。
- **NAS 主动出站**：插件连接器主动 WSS 连接 Gateway，家庭 NAS 无需公网 IP / 端口映射。
- **扫码配对**：一次性二维码（120 秒有效）+ 随机安全码，小程序与插件核对后绑定 `openid ↔ site ↔ device`。
- **小程序能力**：`wx.login` 登录换 uid、站点列表、订阅消息额度/推送；登录、配额与推送全部经中心服务 Hub（必须配置）。
- **管理页**：`/admin` 独立登录页（首次 setup 创建管理员，scrypt 哈希存 SQLite，Cookie + CSRF + 登录失败锁定）；只配置 Hub 地址/ID/Secret、站点与用户授权、审计日志（网关公开地址按当前访问入口自动识别，无需填写）；**不再配置任何小程序 AppID/AppSecret/模板 ID**。
- **两套部署**：Docker Compose（推荐）与本地系统安装（venv + systemd 守护脚本）。
- 不保存小程序 AppID/AppSecret/模板 ID（这些只在 Hub）；`RELAY_MASTER_KEY` / `master.key` 仅用于加密 Hub Gateway Secret 等配置。

当前 Gateway 版本见 `docs/versions.md`（独立服务版本，与配套插件版本分开）。

## 部署方式一：Docker Compose（推荐）

前置：Linux 主机 + Docker Engine + Compose v2。

```bash
git clone https://github.com/chendouzi111/moviepilot-relay-gateway.git
cd moviepilot-relay-gateway

cp .env.example .env
# 编辑 .env：至少修改 RELAY_PUBLIC_BASE_URL、RELAY_HUB_URL、RELAY_HUB_GATEWAY_ID、RELAY_HUB_GATEWAY_SECRET；
# 小程序 AppID/AppSecret/订阅消息模板 ID 只在 Hub 管理页配置；
# 真实密钥只填写在服务器的 .env，不要提交到 Git。
# 默认仅监听 127.0.0.1:18787；可通过 RELAY_BIND/RELAY_PORT 修改。

docker compose up -d --build
docker compose ps
curl http://127.0.0.1:18787/api/relay/healthz
```

查看日志/停止/删除：

```bash
docker compose logs -f relay-gateway
docker compose down
# 数据保存在 ./data（或用 RELAY_DATA_DIR 指定）；删除数据请自行确认后删除该目录。
```

Docker 下持久化数据在容器 `/data`（`relay.db` 与 `master.key`）；建议由 Nginx 提供 HTTPS 反代，见 `docs/install.md` 与 `nginx-relay.conf`。生产环境不要直接把 18787 暴露到公网。

## 部署方式二：本地安装（venv + systemd 守护）

要求：Linux + systemd + Python 3.8+（建议 3.11；缺少 ensurepip 时脚本会回退使用系统 pip3）；root 运行安装脚本。

```bash
git clone https://github.com/chendouzi111/moviepilot-relay-gateway.git
cd moviepilot-relay-gateway

# 安装（默认 /opt/moviepilot-relay-gateway、/etc/moviepilot-relay-gateway、
# /var/lib/moviepilot-relay-gateway、systemd 服务 moviepilot-relay-gateway、用户 relay-gateway）
sudo scripts/install.sh

# 修改 /etc/moviepilot-relay-gateway/relay-gateway.env 后重启服务
sudo scripts/daemon.sh restart
sudo scripts/daemon.sh status
sudo scripts/daemon.sh logs

# 卸载（清理服务和程序），彻底清理加 --purge --remove-user
sudo scripts/uninstall.sh
sudo scripts/uninstall.sh --purge --remove-user
```

本地安装会：

1. 复制 `app.py` 与依赖清单到安装目录；
2. 创建 Python venv 并 `pip install -r requirements.txt`（本地编译/安装依赖）；
3. 生成 `/etc/moviepilot-relay-gateway/relay-gateway.env` 与数据目录；
4. 安装 systemd 服务（进程守护，开机自启、异常自动重启）；
5. 用 `scripts/run.sh` 作为前台运行入口，`scripts/daemon.sh` 管理启停状态。

所有路径/服务名都可用环境变量覆盖，例如测试环境：

```bash
sudo INSTALL_DIR=/opt/moviepilot-relay-gateway-test \
  CONFIG_DIR=/etc/moviepilot-relay-gateway-test \
  DATA_DIR=/var/lib/moviepilot-relay-gateway-test \
  SERVICE_NAME=moviepilot-relay-gateway-test \
  RUN_USER=relaygwtest RELAY_PORT=18888 \
  scripts/install.sh
SERVICE_NAME=moviepilot-relay-gateway-test scripts/daemon.sh status
```

### 脚本说明

| 脚本 | 作用 |
| --- | --- |
| `scripts/install.sh` | 本地安装：创建用户/venv、装依赖、写配置、安装并启动 systemd 服务；`--no-start` 可只安装不启动 |
| `scripts/uninstall.sh` | 停止/禁用服务并删除程序目录；`--purge` 删配置与数据；`--remove-user` 删运行用户 |
| `scripts/run.sh` | 前台运行入口（加载环境变量并 exec uvicorn），systemd 的 `ExecStart` 也调用它 |
| `scripts/daemon.sh` | 进程守护管理：`start｜stop｜restart｜status｜logs｜enable｜disable` |
| `scripts/relay-gateway.service.in` | systemd 服务模板（由 install.sh 替换路径后安装） |

## 配置说明（`.env` / `relay-gateway.env`）

| 配置项 | 说明 |
| --- | --- |
| `RELAY_PUBLIC_BASE_URL` | 对外 HTTPS 地址（写入绑定二维码内容），如 `https://relay.example.com` |
| `RELAY_HUB_URL` / `RELAY_HUB_GATEWAY_ID` / `RELAY_HUB_GATEWAY_SECRET` | **必选**：中心服务 Hub 地址、Gateway ID、Gateway Secret；小程序 AppID/AppSecret/模板 ID 只在 Hub 配置 |
| `RELAY_DB` | SQLite 数据库路径（Docker 固定 `/data/relay.db`） |
| `RELAY_MASTER_KEY_FILE` / `RELAY_MASTER_KEY` | 敏感配置加密主密钥文件/值；不填时自动生成文件 |
| `RELAY_ADMIN_USERNAME` / `RELAY_ADMIN_PASSWORD` | 管理页初始账号；首次访问 `/admin` 会引导 setup，密码哈希存库 |
| `RELAY_COOKIE_SECURE` | `1` 仅 HTTPS 下发送 Cookie；本地 HTTP 调试可设 `0` |
| `RELAY_NEW_SITE_AUTH_DEFAULT` | 新绑定站点默认授权策略：`pending` / `approved` / `denied` |
| `RELAY_SESSION_TTL` / `RELAY_PAIR_TTL` / `RELAY_REQ_TIMEOUT` | 会话有效期、配对码有效期（默认 120 秒）、转发超时（默认 90 秒） |
| `RELAY_HUB_URL` / `RELAY_HUB_GATEWAY_ID` / `RELAY_HUB_GATEWAY_SECRET` | **必选**：Hub 是必须的，不存在关闭 Hub 的独立模式；环境变量仅作为管理页未保存时的部署默认值 |
| `RELAY_WX_MOCK=1` | 仅本地 mock 测试使用，不要用于生产 |
| `RELAY_HOST` / `RELAY_PORT` | 本地 `run.sh` 监听地址/端口（默认 `127.0.0.1:18787`） |

`RELAY_PORT` 同时用于 Docker Compose 的宿主端口映射（默认 `127.0.0.1:18787:8787`）。`RELAY_BIND` / `RELAY_DATA_DIR` / `RELAY_CONTAINER_NAME` / `RELAY_IMAGE_TAG` 仅 Compose 使用。

## 接入 MoviePilot

1. 部署 Gateway 并通过 HTTPS 暴露（Nginx/Caddy + 证书；参考 `nginx-relay.conf`）。
2. 在「微信互联标准版（AgentTrustRelayStd）」或「微信互联网关版（AgentTrustRelay）」插件的 `gateway_url` 中填 Gateway 域名（互联网关版开启内嵌网关时不需要外部 Gateway）。
3. 打开插件页绑定二维码，用「MP小程序公共版」扫码、核对安全码并绑定。
4. 打开 `https://<gateway>/admin` 完成管理员 setup，填写 **Hub 地址、Gateway ID、Gateway Secret**（必填），检查站点授权。
5. 小程序 AppID/AppSecret/订阅消息模板 ID 只在 Hub 管理页配置；登录换 uid、订阅配额与消息推送全部由 Hub 统一处理，网关不保存这些信息。

## 接口与架构

- 接口文档：[docs/api.md](docs/api.md)
- 部署详解（Docker / 本地 / Nginx / 升级 / 卸载）：[docs/install.md](docs/install.md)
- 使用教程：[docs/usage.md](docs/usage.md)
- 项目与连接架构：[docs/architecture.md](docs/architecture.md)
- 版本说明：[docs/versions.md](docs/versions.md)

```text
MP小程序公共版 ──HTTPS/端到端密文──▶ Relay Gateway（本仓库）
                                      ▲  WSS 出站（端到端密文）
                                      │
                          NAS 插件连接器（AgentTrustRelayStd / AgentTrustRelay）
                                      ▼
                              MoviePilot v3 :3000
```

## 安全与脱敏

- 本仓库不包含真实 AppID/AppSecret、域名、管理员密码或任何用户数据；`.env`、`data/`、`master.key` 等已加入 `.gitignore`。
- Gateway 只保存站点/设备公钥、绑定关系、会话、额度等元数据；不保存账号密码/JWT/聊天明文。
- 生产环境必须使用 HTTPS；`/admin` 的 Cookie 默认 Secure，登录失败有 IP 频率锁定。
- 建议用最小权限运行；Docker 仅绑定 `127.0.0.1`，由反向代理对外提供 HTTPS。

## 许可证

MIT（见 `LICENSE`）。
