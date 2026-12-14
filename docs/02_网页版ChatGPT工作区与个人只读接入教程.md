# 02. 网页版 ChatGPT 快速接入与 Chat / Work 分工教程

本教程说明如何将本地 WebAI2PC（Cosmos MCP `v1.2.2`）以最快路径接入网页版 ChatGPT，涵盖 **15 秒设置页 OAuth 2.1 直连** 与 **`Work` 内置 `ChatGPT Sites` 单回合私有桥接部署** 两条标准路线、装好后 **`Chat` / `Work` 模式日常省额度分工**、本地四档权限（`L1..L4`）实时掌控及常见报错排查。

## 一、最快接入双路线与 `Chat` / `Work` 日常分工

1. **路线 A（允许外部自定义 MCP 的账号 · 约 15 秒）：设置页 OAuth 2.1 直连**
   - 公网网关就绪后，在本机控制台 `网页版 ChatGPT` 页签点击 **`仅复制地址`**（复制 `https://<网关域名>/mcp`）。
   - 在本机已登录的网页版 ChatGPT 连接器/插件设置页点击 `+ -> Add custom MCP server`，名称填 `WebAI2PC`，粘贴 `https://<网关域名>/mcp` 并选 `OAuth`。
   - 跳转到本地 `/consent` 授权确认页后，同机浏览器命中 `127.0.0.1` 回环桥接，直接点击 **「本机一键允许连接（免输口令）」** 并完成安装，全程无需启动 `Work` 容器（若在异地或手机浏览器打开授权页，填入控制台 **「已连会话 -> 异地/手机手动配对码」** 中的 `6` 位动态配对码即可）。
2. **路线 B（企业/团队工作区报 `403` 或希望 AI 一键代配 · 约 2 分钟）：`Work` 内置 `ChatGPT Sites` 单回合部署**
   - 当所在工作区限制直接绑定外部自定义 MCP 地址（返回 `403`），或希望由 AI 自动完成配置时，在本机控制台 `网页版 ChatGPT` 页签点击主按钮 **「复制一键配置提示词（发给 Work）」**。
   - 控制台会在本机 `127.0.0.1` 自动签发一枚全功能读写（`/mcp`）且随时可撤销的 `cmcp_` 服务端专用密钥（本机 `oauth.sqlite3` 仅存 `SHA-256` 哈希，零口令、零本地路径外泄；若当前默认通道为 `*.workers.dev` 且同时存在就绪的 `srv.us` 或自有域名通道，还会自动选出非 `workers.dev` 的 `Sites 出站上游地址` 以规避 Cloudflare Worker 互调 `1042/403` 拦截）。
   - 将提示词粘贴发给任意 ChatGPT **`Work` 模式** 对话：提示词直接调用环境内置的 **`ChatGPT Sites`**（`sites.save_version_and_deploy_private`，**无需预先安装 `@Plugin Creator`**，也不打开未登录的云浏览器），将上游地址与 `cmcp_` 密钥写入服务端 Secrets，原样透传全部 `16` 项工具定义与注解，并在**同一回合轮询 `sites.get_deployment_status` 直至 `status="succeeded"` 且 `has_mcp=true`** 自动生成私有插件（若当前环境已装 `Plugin Creator`，会顺带补入 `SKILL.md`）。
3. **安装完成后的日常调用（新开普通 `Chat` 对话省额度 · `Work` 跑跨应用长任务）**
   - **重要提示**：刚完成 `ChatGPT Sites` 部署的那条 `Work` 构建会话本身不会热加载新生成的插件工具表——看到部署完成提示后，直接**新开一个普通 `Chat` 对话**，输入 `@WebAI2PC` 调用 `pc_get_status` 即可验证主机名与工作目录。
   - **普通 `Chat` 模式（本地开发首选）**：日常查改代码、原样修订 `.docx` / `.xlsx`、跑无窗口终端命令与 Python 测试均在普通 `Chat` 模式输入 `@WebAI2PC` 调用，响应快且**零消耗 `Work / Codex` 智能体额度**。
   - **`Work` 模式（跨应用长程交付与定时任务）**：需要融合网盘/邮件/深度研究生成长程交付物，或配置 `Scheduled Tasks` 定时巡检时在 `Work` 模式调用 `@WebAI2PC`。

| 接入路线 | 适用账号场景 | 绑定端点与耗时 | 可用工具与本地安全控制 |
| :- | :- | :- | :- |
| **路线 A：设置页 OAuth 直连** | 允许外部自定义 MCP 连接器的付费网页版账号 | `https://<域名>/mcp`（约 `15` 秒，免开 `Work`） | 完整开放 `16` 项核心读写与执行工具（`L3`/`L4` 可热开 `browser` 与 `desktop` 扩展包）；本地可随时在 Studio 左栏或托盘 `0.1s` 切 `L1` 只读 |
| **路线 B：`Work` 内置 `ChatGPT Sites` 桥接** | 外部自定义 MCP 返回 `403` 的受限工作区，或希望 AI 一键代配 | `https://<域名>/mcp`（约 `2` 分钟，单回合部署私有桥接） | 服务端 `cmcp_` Secret 鉴权，零篡改完整透传 `16` 项核心工具；可在控制台「已连会话」随时单条断开吊销 |
| **免费个人账号（Free）** | 暂未开放自定义 MCP / `Work` | 暂不支持 | OpenAI 当前仅对付费网页版计划开放自定义 MCP 连接 |

## 二、`Work` 单回合一键配置提示词示例与使用步骤

1. **等待网关就绪**：启动 WebAI2PC 打开本地控制台 `http://127.0.0.1:8096`，切到 `网页版 ChatGPT` 页签，待地址栏出现真实 `https://` 地址后按钮自动解锁。
2. **复制并发送到 `Work` 对话**：点击 **「复制一键配置提示词（发给 Work）」**，粘贴到任意 ChatGPT `Work` 模式对话发送（指令精简直达执行动作，零冗余说教）：

```text
插件名称：WebAI2PC
MCP 地址：https://<本机网关域名>/mcp
Sites 出站上游地址：https://<非workers.dev优先网关域名>/mcp
Sites 服务端专用密钥（仅限写入服务端 Secret UPSTREAM_BEARER_TOKEN，严禁写入前端代码或在回复中回显）：cmcp_<本机自动签发的可撤销专用密钥>

请在当前会话直接用内置 ChatGPT Sites 部署仅本人可见（owner-only）的私有 MCP 桥接站点 WebAI2PC，全程严禁打开云浏览器访问 chatgpt.com：
1. 在 .openai/hosting.json 声明 {"capabilities": ["mcp"]}；调用 sites SDK 将 UPSTREAM_MCP_URL 设为上方「Sites 出站上游地址」，将 UPSTREAM_BEARER_TOKEN 设为上方 cmcp_ 密钥。
2. 实现 /mcp 路由原样流式转发至 UPSTREAM_MCP_URL（超时 60s；固定带 Authorization: Bearer <UPSTREAM_BEARER_TOKEN>、Content-Type: application/json、Accept: application/json, text/event-stream、User-Agent: WebAI2PC-Sites/1.0；剔除入站 Origin / Host / Content-Length 头；对无 id 的 JSON-RPC 通知或上游 202 直接返回空体 202 Accepted；原样透传上游全部工具定义与 annotations，严禁改写 schema 或 readOnlyHint）。
3. 调用 sites.save_version_and_deploy_private 并在本回合轮询 sites.get_deployment_status，直至 status="succeeded" 且 has_mcp=true，确认生成 plugin_asdk_app_sites_... 插件且生产 /mcp 对 tools/list 返回 200。
4. 若当前环境已安装 Plugin Creator，保留 .app.json 绑定补入简短 skills/webai2pc/SKILL.md（说明多端工具用法）；若未安装则跳过此步。
5. 完成后仅简明告知插件链接/ID，并提示我新开普通 Chat 对话通过 @WebAI2PC 调用 pc_get_status 验证（当前构建会话未挂载新插件工具表，无需在本会话试调 pc_get_status）。
```

3. **新开普通 `Chat` 对话验证连通**：收到插件就绪回复后，新开普通 `Chat` 对话发送 `@WebAI2PC 请调用 pc_get_status 确认连接我的电脑，并查看当前项目的目录结构`。
4. **本地掌控只读与吊销**：无需在网页端维护多套只读/读写插件——需要临时限制 AI 仅做只读代码审阅时，直接在本地 Studio 首页左栏点击 `只读（L1）`（或托盘菜单一键切只读）立即生效；如需在本地无浏览器 CLI 中使用 Bearer 鉴权，也可在 **「已连会话 -> 高级：本地 CLI 专用密钥」** 按需签发或单条撤销 `cmcp_` 密钥。

## 三、协议安全与无状态传输机制

1. **OAuth 2.1 + PKCE 与哈希存储**：公网连接强制校验 `PKCE S256` 与官方回调域名白名单，所有 OAuth 令牌与 `cmcp_` 专用密钥在 `oauth.sqlite3` 中仅存 `SHA-256` 摘要（磁盘零明文留存）。
2. **底层 RFC 8707 受众隔离**：除默认全功能 `/mcp` 主端点外，底层保留可选 `/mcp/readonly` 协议端点供受众隔离集成场景按需调用；锁定 `server:read` 作用域的只读凭据跨端点访问 `/mcp` 时由鉴权层直接拦截返回 HTTP `403`（`forbidden_cross_resource`）。
3. **无状态传输与休眠无缝恢复**：服务端启用 `StreamableHTTPSessionManager(stateless=True, json_response=True)` 与 `refresh_replay` 并发刷新宽限缓存，本地服务重启或 Cloudflare 网关唤醒后原对话无需重绑即可继续调用。

## 四、常见报错与排查方法

| 报错现象或状态码 | 产生原因 | 排查与解决步骤 |
| :- | :- | :- |
| **「复制一键配置提示词（发给 Work）」按钮置灰** | 本地尚未开启公网 HTTPS 通道，或通道正在握手中 | 点击顶部连接卡开启默认网关（或前往 `#settings/gateways` 打开任一通道开关），待地址栏显示真实 `https://` 地址后按钮自动解锁 |
| **设置页手动添加外部自定义 MCP 报 `403`** | 所在企业/团队工作区策略未放行外部自定义 MCP 直连 | 直接点控制台 **「复制一键配置提示词（发给 Work）」** 发给任意 `Work` 对话，由内置 `ChatGPT Sites` 单回合部署私有桥接即可绕过外部绑定限制 |
| **`Sites` 出站连接 `*.workers.dev` 返回 `1042/403`** | Cloudflare 默认拦截跨账号 Worker 直接互调 `*.workers.dev` | 在本地控制台 `#settings/gateways` 同时开启「方式 1 · OpenSSH 免登录直连（`srv.us`）」或为 Cloudflare 绑定自定义域名，再重新复制提示词 |
| **部署完 `Sites` 后当前 `Work` 会话找不到 `pc_get_status`** | ChatGPT 会话在启动时固定工具表，构建会话不会热挂载刚发布的插件 | 直接**新开一个普通 `Chat`（或新 `Work`）对话**，输入 `@WebAI2PC` 选中插件后发送指令即可正常调用 |
| **开启扩展包或改前缀后未看到新工具** | ChatGPT 缓存了旧工具元数据快照 | 在连接器/插件详情页点击 **Refresh（刷新）** 后新建对话调用 |
| **返回 `ERR_READONLY_WORKSPACE` 或 `ERR_OFFICE_FILE_LOCKED`** | 目标位于只读参考目录（或当前处于 `L1` 只读档），或 `.docx` / `.xlsx` 正被本地 Word / Excel 打开占用 | 在本地控制台左栏切回 `L3 工作区开发` / 设为可读写；遇到 Office 锁表时先按 `Ctrl+S` 保存并关闭本地文档窗口再重试 |
