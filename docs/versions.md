## v1.1.2

- 完善手动授权流程：待授权用户可完成绑定但无法调用接口；错误提示明确为“账号待网关管理员授权或已被禁止”。

## v1.1.1

- 修复站点「禁止访问」时已授权用户仍能访问的问题；禁止访问阻止该站点全部用户。

## v1.1.0

- 网关管理页取消“站点管理员/普通用户”角色区分：所有已绑定用户由网关管理员统一管理，可绑定数为站点上限，每个用户可单独设置授权；点击站点名称展开全部用户。
- 移除“Gateway 公开地址”输入框，按当前访问入口/环境变量自动识别。
- 新用户默认授权：自动授权/手动授权/禁止访问；手动授权时新绑定用户为待授权，需网关管理员允许后才能使用。
- 小程序公共版网关管理页同步更新。

# 版本说明（MoviePilot Relay Gateway）

本仓库为独立网关服务；版本号独立于 `AgentTrustRelayStd` / `AgentTrustRelay` 插件版本。

## v1.0.4

- 修复管理页保存 Hub Secret 时重复加密导致 Hub 未就绪的问题。

## v1.0.3

- 修复读取 Hub Secret 时 `setting_get` 已解密又被 `dec_secret` 二次解密，导致管理页保存 Hub 后仍显示未就绪。

## v1.0.2（Hub 必选，管理页收口）

- **Hub 是必须的中心服务**，不存在“可选 Hub”或独立模式；管理页只配置 Hub 地址/Gateway ID/Gateway Secret（保存到 DB，环境变量仅作默认值）、站点与用户授权（网关公开地址自动识别）。
- 管理页移除默认小程序配置（AppID/AppSecret/模板 ID）；小程序 AppID/AppSecret/模板 ID 只在 Hub 管理页配置。
- 网关不再读取 RELAY_WX_APPID/RELAY_WX_SECRET/RELAY_WX_TEMPLATE_ID/RELAY_WX_STATE；`.env.example` 与安装脚本只保留 Hub 配置项。
- 小程序公共版网关管理页同步改为配置 Hub，并更新所有介绍/安装/使用/架构文档。

## v1.0.1（安全修复）

- 管理页登录锁定改为按真实客户端 IP 独立计数：优先 `X-Real-IP`，其次 `X-Forwarded-For` 最后一跳，避免反向代理后所有用户共用 `127.0.0.1` 被误锁，同时防止客户端伪造 XFF 首跳绕过限流。
- 保留登录/初始化响应中的管理 token（兼容小程序网关管理页 Bearer 调用），同时继续设置 HttpOnly Cookie。
- Nginx 示例增加 `X-Real-IP` 透传与 HTTP→HTTPS 强制跳转；支持本地安装脚本在缺少 ensurepip 时回退系统 pip。
- 与插件内置网关同步安全修复。

## v1.0.0（初始独立仓库版本）

- 独立仓库提供完整 Relay Gateway：端到端加密盲中转、扫码配对、小程序登录换 uid、订阅消息推送、站点/成员管理、Hub 客户端、管理页（Cookie+CSRF/scrypt/IP 锁定）。
- 提供两套部署方式：
  - Docker Compose（推荐）：`Dockerfile` + `docker-compose.yml` + `.env.example`；
  - 本地安装：`scripts/install.sh`（venv + systemd）、`scripts/uninstall.sh`、`scripts/run.sh`、`scripts/daemon.sh`、`scripts/relay-gateway.service.in`。
- 提供 Nginx WebSocket/流式反代示例、安装/使用/接口/架构文档。

## 与插件仓库的关系

- 小程序公共版链路：`MP小程序公共版` → 本 Gateway → 插件连接器 → MoviePilot。
- `AgentTrustRelayStd`（微信互联标准版）：连接外部 Gateway（本仓库）。
- `AgentTrustRelay`（微信互联网关版）：插件内置同一 Gateway 能力；也可关闭内嵌网关后连接本仓库。
- 插件内置独立签到核心不依赖本服务；本服务不负责站点签到。
