# 项目架构与连接架构

## 连接架构

```text
┌────────────────────┐    HTTPS / 端到端加密信封     ┌─────────────────────────────┐
│ MP小程序公共版      │ ─────────────────────────────▶ │ MoviePilot Relay Gateway     │
│ （用户手机）        │ ◀───────────────────────────── │ （本仓库，默认 127.0.0.1:8787） │
└────────────────────┘                                │  ├─ /api/relay/*（小程序/配对） │
                                                      │  ├─ /api/admin/*（管理页）      │
                                                      │  └─ /api/relay/connector/ws    │
                                                      └──────────────▲──────────────┘
                                                                     │ WSS 出站（端到端密文）
                                                                     │
                                                        ┌────────────┴────────────┐
                                                        │ NAS 插件连接器            │
                                                        │ AgentTrustRelayStd /     │
                                                        │ AgentTrustRelay          │
                                                        └────────────┬────────────┘
                                                                     ▼
                                                              MoviePilot v3 :3000
```

- 小程序不直接连 NAS；NAS 插件连接器主动出站 WSS 到 Gateway，家庭网络无需公网 IP/端口映射。
- Gateway 只做密文盲转发与小程序/网关元数据管理；看不到账号密码/JWT/聊天/通知明文。
- **Hub 是必须的**：Gateway 不保存小程序 AppID/AppSecret/订阅消息模板，只保存 Hub 地址、Gateway ID、Gateway Secret；登录换 uid、订阅配额与推送全部经中心 Hub 完成。

## 进程/模块结构

```text
app.py                 FastAPI 单文件服务：SQLite（relay.db）、连接器 WebSocket、
                       小程序/插件 API、管理页 HTML/JS、Hub 客户端
requirements.txt       FastAPI、uvicorn、websockets、PyNaCl、qrcode、httpx
Dockerfile             python:3.11-slim 镜像
docker-compose.yml     Compose 部署（build + .env + ./data:/data + healthcheck）
scripts/install.sh     本地安装（venv + 配置 + systemd）
scripts/uninstall.sh   本地卸载（可 --purge --remove-user）
scripts/run.sh         前台运行入口 / systemd ExecStart
scripts/daemon.sh      systemd 进程守护管理脚本
scripts/relay-gateway.service.in  systemd unit 模板
nginx-relay.conf       Nginx WebSocket/流式反代示例
docs/                  安装/使用/接口/架构/版本文档
```

## 数据与状态

| 文件/数据 | 位置 | 说明 |
| --- | --- | --- |
| SQLite 元数据 | `RELAY_DB`（Docker `/data/relay.db`；本地 `/var/lib/.../relay.db`） | 站点、成员/设备公钥、绑定、会话、额度、管理员、设置、审计 |
| 主密钥 | `RELAY_MASTER_KEY_FILE`（同数据目录 `master.key`） | 加密保存需要持久化的敏感配置；丢失后旧密文无法解密 |
| 环境配置 | `.env`（Docker）或 `/etc/moviepilot-relay-gateway/relay-gateway.env`（本地） | 不含在 Git 中 |

## 两套部署的差异

| 项目 | Docker Compose（推荐） | 本地安装 |
| --- | --- | --- |
| 运行环境 | 容器内固定 Python 3.11 + 依赖 | 系统 Python venv |
| 进程守护 | Docker `restart: unless-stopped` | systemd service（自动重启/开机自启） |
| 数据目录 | `${RELAY_DATA_DIR:-./data}:/data` | `/var/lib/moviepilot-relay-gateway`（可覆盖） |
| 配置 | `.env`（同目录，Compose 读取） | `/etc/moviepilot-relay-gateway/relay-gateway.env` |
| 端口绑定 | `RELAY_BIND:RELAY_PORT -> 8787`（默认 127.0.0.1:18787） | `RELAY_HOST:RELAY_PORT`（默认 127.0.0.1:18787） |

## 安全模型

- 管理页：scrypt 密码哈希、HttpOnly+Secure+SameSite=Strict Cookie、CSRF、IP 失败锁定。
- 小程序/插件：端到端加密信封；Gateway 仅转发密文。
- 小程序 AppSecret 只在 Hub 加密保存；网关和插件都不保存；审计不记录密钥；仓库 `.env.example` 仅占位符。
- 网络：默认仅 loopback 监听；对外由 Nginx HTTPS 反代，WebSocket 与 RPC 流式需按 `docs/install.md` 配置。
