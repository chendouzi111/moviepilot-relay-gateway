# 使用教程（MoviePilot Relay Gateway）

## 1. 启动后检查

```bash
curl http://127.0.0.1:18787/api/relay/healthz
# 期望返回 {"ok":true,...}
```

公网部署后打开：

```text
https://relay.example.com/admin
```

## 2. 管理员初始化与登录

- 首次访问 `/admin` 会检测是否已配置管理员：
  - 未配置：页面进入 setup 流程，输入管理员账号/密码创建（存储为 scrypt 哈希，不保存明文）；
  - 已配置：使用登录表单；登录成功后使用 HttpOnly + Secure + SameSite=Strict Cookie 会话与 CSRF 令牌。
- 若环境变量设置了 `RELAY_ADMIN_PASSWORD`，首次初始化会作为初始密码种子；之后以数据库中的管理员哈希为准。
- 同一来源 IP 连续登录失败 5 次会锁定 10 分钟。
- 管理页内可修改管理员账号/密码；环境变量仅用于首次引导。

## 3. 管理页功能

- **概览**：在线站点（连接器 WebSocket 数）、站点/成员/设备数、会话与推送概况。
- **站点授权**：站点名称（插件上报，只读）、默认授权策略（pending/approved/denied）、站点启用状态、每站点绑定上限、成员列表（openid、用户授权 inherit/approved/denied、设备数）。
- **中心服务 Hub（必须）**：填写 Hub 地址、Gateway ID、Gateway Secret；登录换 uid、订阅配额与消息推送全部经 Hub。
- **站点与用户授权**：配置新接入站点默认授权、站点可绑定数、新用户默认授权（手动授权/自动授权/禁止访问）与每个已绑定用户的授权；网关公开地址自动使用当前访问入口，无需填写；不再提供小程序 AppID/AppSecret/模板 ID 配置。
- **审计**：管理操作记录（脱敏，不记录密钥）。

## 4. 与 MoviePilot 插件配合

1. 在 MoviePilot 安装已启用插件：
   - 「微信互联标准版」`AgentTrustRelayStd`：适合已有独立 Gateway；在插件填 `gateway_url`（只填域名，插件自动识别独立/插件版网关）。
   - 「微信互联网关版」`AgentTrustRelay`：可直接使用内置 Relay Gateway，也可以关闭内嵌网关后连接本服务。
2. 插件页连接成功后显示绑定二维码与随机安全码（120 秒有效）。
3. 打开「MP小程序公共版」→ 绑定 NAS → 扫码 → 核对安全码 → 确认绑定。
4. 选择站点 → 使用 MoviePilot 账号登录；小程序请求经 Gateway 端到端加密转发到 NAS 插件连接器。
5. **Hub 是必选的**：所有网关都必须配置 Hub 地址、Gateway ID、Gateway Secret；不存在“独立模式”或“可选 Hub”。小程序 AppID/AppSecret/订阅消息模板 ID 只在 Hub 管理页配置。

## 5. 订阅消息

- 小程序内授权订阅消息，每次允许 +1，额度上限 200；插件/Gateway 记录额度。
- Hub 使用自己的模板 ID 与 AppSecret 换取 access_token 并发送；令牌过期自动刷新重试；Gateway 不持有 AppSecret。
- 推送失败常见：额度为 0（43101）、Hub 中模板/AppID 配置错误、用户未授权。

## 6. 日常运维

- Docker：`docker compose logs -f relay-gateway`；备份 `data/relay.db` 与 `data/master.key`（丢失 master.key 会导致已保存的加密配置无法解密）。
- 本地：`sudo scripts/daemon.sh status|restart|logs`；同样备份 `relay.db` 与 `master.key`。
- 修改配置后重启服务；Gateway 会重新建立连接器会话，站点自动重连。
- 解绑/删除站点：在插件页解绑设备，或在管理页站点成员处调整；删除站点数据前请确认对应插件已不再使用。

## 7. 故障排查

- 插件页不显示二维码：确认插件连接器已连接（`/api/relay/healthz` 的在线站点数 ≥1），且 `gateway_url` 为正确 HTTPS 域名。
- 502/504：检查 Nginx WebSocket Upgrade 与超时配置，以及 Gateway 是否在运行。
- 401/403：检查 Hub 地址、Gateway ID、Gateway Secret 是否与 Hub 管理页创建的一致；小程序 AppID/AppSecret/模板在 Hub 管理页检查。
- 登录 `/admin` 失败：确认 HTTPS 下 Cookie Secure；查日志；等待 IP 锁定解除。
- 本地安装的 `run.sh` 报配置/端口错误：检查 `/etc/moviepilot-relay-gateway/relay-gateway.env` 的 `RELAY_HOST`/`RELAY_PORT`。
