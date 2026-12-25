# 接口文档（MoviePilot Relay Gateway）

## 通用

- 默认监听 `127.0.0.1:18787`（容器内 `8787`）。
- JSON API 返回 `{success: bool, data?: any, message?: string}`；错误由 HTTPException 返回 `{success:false, detail:"..."}`。
- 小程序会话：`POST /api/relay/auth/wx` 返回 `token`，后续 `Authorization: Bearer <token>`。
- 插件连接器凭据：站点创建时返回 `site_id` + `site_secret`，插件请求带 `X-Site-Id` / `X-Site-Secret`（或等价授权头，以实际请求头为准）。
- 管理页使用 HttpOnly Cookie 会话 + CSRF；脚本/自动化可先登录 `/api/admin/login` 获取 cookie/csrf。

## 小程序 / 公共 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/relay/healthz` | 健康检查（在线站点数等） |
| POST | `/api/relay/auth/wx` | `{code}` → 使用 `wx.login` code 登录，返回 `{token, sites[]}`（Hub 模式经 Hub 换 uid） |
| GET | `/api/relay/sites` | 当前用户绑定的站点与设备 |
| GET | `/api/relay/wx/config` | 站点凭据：返回微信推送是否就绪（不返回密钥） |
| POST | `/api/relay/wx/bind` | 站点凭据 + `{code}`：绑微信 openid（AppID/AppSecret 只存在网关） |
| GET | `/api/relay/wx/quota` | 查询订阅消息额度 |
| POST | `/api/relay/wx/quota` | 上报/增加订阅授权额度（上限 200） |
| POST | `/api/relay/wx/subscribe/send` | 站点凭据 + `{openid, data}`：发送订阅消息（Hub 模式由 Hub 发送） |
| POST | `/api/relay/site/pair/create` | 插件后端创建一次性配对（`X-Site-Id` + `X-Site-Secret`）→ token + QR SVG data URI |
| POST | `/api/relay/pair/info` | 小程序会话 + `{token}` → 站点名称/公钥/指纹/有效期 |
| POST | `/api/relay/pair/complete` | 小程序会话 + `{token, device_id, device_pubkey}` → 绑定 openid↔site↔device 并通知连接器 |
| POST | `/api/relay/site/unbind` | 插件通知解绑设备 |
| GET | `/api/relay/site/members` | 站点成员与绑定上限 |
| POST | `/api/relay/rpc/{site_id}` | `{device_id, box, stream}`：端到端加密 RPC；`stream=true` 返回 NDJSON 加密分片 |
| WS | `/api/relay/connector/ws` | NAS 插件连接器长连接（hello 认证） |

## 管理页 API（`/api/admin/*`，Cookie + CSRF）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/admin` | 管理页面（登录/setup/站点/配置/Hub） |
| GET | `/api/admin/status` | 是否已配置管理员（setup/login 判断） |
| POST | `/api/admin/setup` | 首次创建管理员账号 |
| POST | `/api/admin/login` | 管理员登录（写 Cookie，返回 CSRF） |
| POST | `/api/admin/logout` | 退出登录 |
| GET | `/api/admin/me` | 当前管理员与 CSRF |
| PUT | `/api/admin/account` | 修改账号/密码（需当前密码） |
| GET | `/api/admin/overview` | 站点/成员/在线连接/配置概览 |
| PUT | `/api/admin/settings` | 更新小程序默认配置（AppSecret 不回显，留空不改） |
| PUT | `/api/admin/hub` | 更新 Hub 配置（地址/ID/Secret/启用） |
| PUT | `/api/admin/sites/{site_id}` | 更新站点默认授权、启用状态、绑定上限 |
| PUT | `/api/admin/sites/{site_id}/members/{openid}` | 更新成员授权状态/昵称 |

## 端到端加密信封

- 小程序与插件连接器通过 NAS 连接器提供的站点公钥做 X25519 ECDH，得到 `shared_key`。
- `box = base64(nonce24 + secretbox(json(inner), nonce, shared_key))`
- `inner = {method, path, headers, body_b64}`；`path` 为 MoviePilot API 路径。
- Gateway 只看到 `{site_id, device_id, box}`，无法解密账号密码、JWT、聊天或通知明文。
- 流式响应：首段明文 JSON 头（含 status），后续加密 NDJSON 分片。

## 环境变量（摘要）

完整列表见仓库根 `.env.example` 与 `docs/install.md`：

- `RELAY_DB`、`RELAY_MASTER_KEY_FILE` / `RELAY_MASTER_KEY`
- `RELAY_PUBLIC_BASE_URL`
- `RELAY_WX_APPID` / `RELAY_WX_SECRET` / `RELAY_WX_TEMPLATE_ID` / `RELAY_WX_STATE` / `RELAY_WX_MOCK`
- `RELAY_ADMIN_USERNAME` / `RELAY_ADMIN_PASSWORD` / `RELAY_COOKIE_SECURE`
- `RELAY_NEW_SITE_AUTH_DEFAULT`、`RELAY_SESSION_TTL`、`RELAY_PAIR_TTL`、`RELAY_REQ_TIMEOUT`
- `RELAY_HUB_ENABLED` / `RELAY_HUB_URL` / `RELAY_HUB_GATEWAY_ID` / `RELAY_HUB_GATEWAY_SECRET`
- `RELAY_HOST` / `RELAY_PORT`（本地 run.sh）、`RELAY_BIND` / `RELAY_DATA_DIR`（Compose）

## 示例

```bash
# 健康检查
curl http://127.0.0.1:18787/api/relay/healthz

# 小程序登录（code 来自 wx.login）
curl -X POST http://127.0.0.1:18787/api/relay/auth/wx \
  -H 'Content-Type: application/json' -d '{"code":"test-code"}'

# 查看管理页状态
curl http://127.0.0.1:18787/api/admin/status
```
