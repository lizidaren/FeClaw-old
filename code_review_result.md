# FeClaw + FirstEntrancePlatform 代码审查报告

> 审查日期: 2026-05-12
> 对照文档: FeClaw/REQUIREMENTS_CHECK.md
> 审查范围: FeClaw/ + FirstEntrancePlatform/ (排除旧版 v0.2、node_modules/、.git/)

---

## 概述

| 模块 | 状态 | 完成度 |
|------|------|--------|
| 1. 统一认证系统 (OAuth) | ⚠️ 部分实现 | 85% |
| 2. Agent 创建与初始化 | ✅ 已实现 | 100% |
| 3. 网页聊天渠道 | ✅ 已实现 | 95% |
| 4. 微信渠道 | ✅ 已实现 | 95% |
| 5. Agent 引擎核心 | ⚠️ 部分实现 | 90% |
| 6. 工具调用系统 | ⚠️ 部分实现 | 80% |
| 7. 静态网站托管 | ✅ 已实现 | 100% |
| 8. 记忆与持久化 | ⚠️ 部分实现 | 85% |
| 9. Heartbeat / Cron | ✅ 已实现 | 95% |
| 10. 权限与工作空间 | ✅ 已实现 | 100% |
| 11. UI / Liquid Glass | ✅ 已实现 | 100% |
| 12. 图片去重服务 | ✅ 已实现 | 100% |
| 13. 沙箱与安全 | ✅ 已实现 | 95% |
| 14. 部署配置 | ✅ 已实现 | 95% |
| 15. 旧版 v0.2 代码 | ⏭️ 不审查 | N/A |

**总体结论**: 核心功能已实现，5 个重点 bug 需要修复，5 个工具函数缺失。

---

## 1. 统一认证系统 (OAuth) — ⚠️ 部分实现

### 逐条检查

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 1.1 | Platform 用户注册 | ⚠️ | `POST /api/auth/register` 故意返回 403，逻辑代码存在但被禁用 |
| 1.2 | Platform 用户登录 (bcrypt) | ✅ | `AuthService.login()` 使用 bcrypt 验证，支持用户名或邮箱 |
| 1.3 | OAuth2 authorization code grant | ✅ | 完整流程: authorize → confirm → code → token |
| 1.4 | 客户端注册 | ⚠️ | 硬编码在 `oauth_service.py` 中 (feclaw + firstentrance_app)，无动态注册 API |
| 1.5 | 授权码一次性使用 | ✅ | `consume_authorization_code()` 标记 used=True |
| 1.6 | Access token 生成与验证 (JWT) | ⚠️ | OAuth access token 用 HS256，但 `OAUTH_ACCESS_TOKEN_EXPIRE`=3600s 与 `/api/auth/login` 的 7 天不一致 |
| 1.7 | JWKS 端点 | ❌ **路径错误** | 在 `/oauth/jwks`，非需求指定的 `/.well-known/jwks.json` |
| 1.8 | Liquid Glass 授权页 | ✅ | `oauth_authorize.html` 使用 Liquid Glass 样式 |
| 1.9 | JWT 密钥对 | ✅ | `keys/private.pem` + `keys/public.pem`，用于 RS256 ID Token |
| 1.10 | FeClaw OAuth Login 入口 | ⚠️ | `/api/oauth/login` 存在，但旧的 `/api/v0.2/user/login` 也同时存在，非"统一"入口 |
| 1.11 | Authorization code → Token exchange | ✅ | `OAuthService.exchange_code_for_token()` |
| 1.12 | JWT 验证与刷新 | ❌ **Bug** | `verify_platform_jwt()` 默认使用 `"platform_secret_key"` 作为 secret，但 Platform 实际使用 `"firstentrance_platform_secret_change_in_production"`，**JWT 验证会失败** |
| 1.13 | Session 管理 | ✅ | Cookie 存储 auth_token |
| 1.14 | 用户信息获取 | ✅ | `/api/oauth/me` 端点存在 |

### 关键 Bug

**Bug #1: JWT Secret 不匹配** (`FeClaw/services/oauth_service.py:107`)
```python
secret = platform_secret or "platform_secret_key"  # ← 错误!
```
Platform 实际 JWT_SECRET 为 `"firstentrance_platform_secret_change_in_production"`，FeClaw 无法正确验证 Platform 签发的 token。

**Bug #2: JWKS 路径不符合规范** (`FirstEntrancePlatform/routers/oauth.py:335`)
需求指定 `/.well-known/jwks.json`，实际路由为 `/oauth/jwks`。OIDC Discovery 要求该路径。

**Bug #3: 非统一登录入口** (`FeClaw/routers/user.py`)
旧的 `/api/v0.2/user/login` 和 `/api/v0.2/user/register` 仍然活跃，用户可通过旧系统绕过 OAuth 认证。

---

## 2. Agent 创建与初始化 — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 2.1 | AgentProfile 表 | ✅ | 含 agent_hash, name, model, personality, tools, totp_secret, status |
| 2.2 | 模板系统 | ✅ | identity.md, memory.md, soul.md, user.md 在 `agent_templates/` |
| 2.3 | agent_profiles/ 目录 | ✅ | 每个 Agent 一个目录，含 config.json, persona.md, tools.json |
| 2.4 | 首次登录自动创建 | ✅ | `ensure_default_agent_5178()` 在 main.py lifespan 中调用 |
| 2.5 | 工具列表自动配置 | ✅ | 基于 `tools.json` + 权限 |
| 2.6 | Agent 配置可修改 | ✅ | `/api/console/agents/{id}/config` PUT 端点 |
| 2.7 | 多 Agent 支持 | ✅ | 控制台创建新 Agent `/api/console/agents` POST |

---

## 3. 网页聊天渠道 — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 3.1 | 子域名路由 | ✅ | `{hash}.feclaw.chat/` 通过 `feclaw_domain.py` 实现 |
| 3.2 | 聊天页 | ✅ | `/chat/` 返回 Jinja2 模板 + 内联 HTML |
| 3.3 | 文件管理页 | ✅ | `/files/` 含完整文件管理器 |
| 3.4 | 初始化页 | ✅ | `/initialize` 返回 INITALIZE_HTML |
| 3.5 | SSE 流式响应 | ✅ | `AgentService.chat_with_tools()` 逐 token yield |
| 3.6 | 工具调用结果展示 | ✅ | `ChatEventType.TOOL_CALL` 和 `TOOL_RESULT` 事件 |
| 3.7 | 多轮对话 | ✅ | `working_messages.copy()` 维护对话历史 |
| 3.8 | 会话管理 | ✅ | `ConversationSession` 表，新会话/继续会话 |
| 3.9 | 对话历史保存 | ✅ | `ChatHistory` 表保存 |
| 3.10 | 文件列表 | ✅ | VFS 路径通过 COS API 列出 |
| 3.11 | 文件上传/下载/删除 | ✅ | 含 COS 预签名 URL 上传 |
| 3.12 | 权限控制 | ✅ | PermissionService 校验 |
| 3.13 | RFC 6238 TOTP | ✅ | 使用 pyotp 标准实现 |
| 3.14 | 30 秒窗口 + 5 分钟宽限 | ✅ | INTERVAL=30, VALID_WINDOWS=10 |
| 3.15 | JWT 14 天有效期 | ✅ | JWT_EXPIRE_DAYS=14 |
| 3.16 | Agent 级绑定 | ✅ | TOTP secret 存储在 AgentProfile.totp_secret |

**小问题**: `ChatService._load_history()` 方法体为 `pass`（TODO 未完成），历史加载实际由其他路径处理（`agent_service.py` 的 `_compact_context` 和 `ChatContext`）。

---

## 4. 微信渠道 — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 4.1 | 微信消息接收/发送 | ✅ | 通过 iLink 协议，`wechat_service.py` + `wechatbot_sdk/` |
| 4.2 | 文字消息→LLM | ✅ | `stream_ai_service()` 处理文字消息 |
| 4.3 | 图片消息→VLM→LLM | ✅ | 图片下载 → 视觉分析 → LLM 回复 |
| 4.4 | 消息存储 | ✅ | `wechat_messages` 表，按 agent_hash 隔离 |
| 4.5 | 完整 iLink 协议 | ✅ | protocol.py, client.py, auth.py, crypto.py, types.py, errors.py |
| 4.6 | 凭证持久化 | ✅ | `WeChatBinding` 表 ilink_token JSON 字段 |
| 4.7 | 重启恢复 | ✅ | `ensure_message_handler()` 从数据库恢复 |
| 4.8 | iLink API 认证头 | ✅ | Authorization Bearer + AuthorizationType + X-WECHAT-UIN |
| 4.9 | end_conversation 按 Agent 更新 | ✅ | `agent_tools_service.py:1904` 更新 session_reset_at |

---

## 5. Agent 引擎核心 — ⚠️ 部分实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 5.1 | 多模型支持 | ⚠️ | DeepSeek, Doubao, ZhipuAI 已实现。GLM 通过 ZhipuAI provider 访问（同 API base）。**Kimi 未作为独立 LLM provider 实现**，仅用于搜索 |
| 5.2 | 流式调用 | ✅ | `chat_with_tools_stream()` 完整实现 |
| 5.3 | 非流式调用 | ✅ | `chat_with_tools()` 完整实现 |
| 5.4 | 工具调用 | ✅ | Function calling 格式，支持 tool_calls 返回 |
| 5.5 | 可配置超时 | ✅ | httpx.AsyncClient timeout=120.0 |
| 5.6 | Agent 身份 (persona) | ✅ | 从 VFS `/workspace/agent/soul.md` 读取 |
| 5.7 | 可用工具列表 | ✅ | `_get_tool_definitions()` 返回 20+ 工具 |
| 5.8 | 用户信息注入 | ✅ | `/workspace/agent/user.md` |
| 5.9 | VFS 工作空间路径 | ✅ | 在 ChatService.build_system_prompt() |
| 5.10 | 记忆上下文注入 | ✅ | `/workspace/agent/memory.md` |
| 5.11 | L2 历史剪裁 | ✅ | `_l2_shear()` 删除重复包装器 |
| 5.12 | L3 微压缩 | ✅ | `_l3_micro_compact()` 双路径 |
| 5.13 | L4 上下文崩溃 | ✅ | `_l4_context_crash()` 分组折叠 |
| 5.14 | pre_compact_memory_save | ✅ | 压缩前发送指令让 Agent 保存记忆 |
| 5.15 | 41 个测试用例 | ⚠️ | `test_message_compactor.py` 存在但未验证用例数 |

---

## 6. 工具调用系统 — ⚠️ 部分实现 (80%)

### VFS 虚拟文件系统 — ✅ 100%

| 命令 | 状态 | 命令 | 状态 |
|------|------|------|------|
| ls | ✅ | cd | ✅ |
| pwd | ✅ | cat | ✅ |
| head | ✅ | tail | ✅ |
| echo | ✅ | grep | ✅ |
| find | ✅ | touch | ✅ |
| mkdir | ✅ | rm | ✅ |
| rmdir | ✅ | cp | ✅ |
| mv | ✅ | wc | ✅ |
| stat | ✅ | sort | ✅ |
| uniq | ✅ | cut | ✅ |
| diff | ✅ | date | ✅ |
| 命令链 | ✅ | AST 解析 | ✅ |

### 联网搜索 — ✅ 100%

| # | 需求 | 状态 |
|---|------|------|
| L1: 腾讯搜狗 (30s) | ✅ |
| L2: Kimi 搜索 (60s) | ✅ |
| L3: 百度千帆 (90s) | ✅ |
| 缓存 (MD5, 300s TTL, 200条) | ✅ |
| 降级链 L3→L2→L1→Bing CN | ✅ |
| Bing CN fallback | ✅ |
| auto 级别选择 | ✅ |

### 其他工具 — ⚠️ 5 个缺失

| # | 工具 | 状态 | 说明 |
|---|------|------|------|
| 6.1 | spawn_subagent | ✅ | timeout/retry/stats/summary 全部支持 |
| 6.2 | file_permission_ask/grant/list | ✅ | 三个工具均实现 |
| 6.3 | memory_save | ✅ | 写入每日 memory/YYYY-MM-DD.md |
| 6.4 | web_search / multi_web_search | ✅ | 三级搜索 + 多引擎 |
| 6.5 | text_extract OCR | ❌ **缺失** | 代码中完全不存在 |
| 6.6 | text_summarize | ❌ **缺失** | 代码中完全不存在 |
| 6.7 | text_translate | ❌ **缺失** | 代码中完全不存在 |
| 6.8 | image_generate | ❌ **缺失** | 火山引擎 Doubao Seedream 4.0/5.0 未实现 |
| 6.9 | html_render | ❌ **缺失** | 代码中完全不存在 |

---

## 7. 静态网站托管 — ✅ 已实现 (100%)

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 7.1 | StaticSite 表 | ✅ | user_id, subdomain, root_path, status, custom_cname, cname_verified |
| 7.2 | StaticSiteUsage 表 | ✅ | 访问统计 |
| 7.3 | StaticSiteVisitLog 表 | ✅ | 访问日志 |
| 7.4 | CRUD 站点管理 API | ✅ | 完整 REST API |
| 7.5 | 文件上传/删除/列表 | ✅ | COS 存储 |
| 7.6 | 访问统计 | ✅ | visit_count, bandwidth, unique_ips |
| 7.7 | CNAME 验证 | ✅ | dnspython DNS 查询 |
| 7.8 | 公开访问路由 | ✅ | 子域名解析 → COS 文件服务 |
| 7.9 | 30+ MIME 类型 | ✅ | 实际有 35+ |
| 7.10 | 默认首页 index.html | ✅ | 含 index.htm 回退 |
| 7.11 | SPA 支持 | ✅ | 自动添加 .html 后缀 |
| 7.12 | 自定义 404 页面 | ✅ | 支持 404.html |
| 7.13 | 访问统计自动记录 | ✅ | `record_visit()` 异步记录 |

---

## 8. 记忆与持久化 — ⚠️ 部分实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 8.1 | memory/YYYY-MM-DD.md 格式 | ✅ | MemoryService 实现 |
| 8.2 | Slot 编号 | ✅ | [Slot1] - [SlotN] 格式 |
| 8.3 | 工作日志记录 | ✅ | `append_slot()` |
| 8.4 | 决策记录 | ✅ | 结论提取 |
| 8.5 | MEMORY.md 格式 | ✅ | 索引 + 主题章节 |
| 8.6 | 提炼规则 | ✅ | `promote_to_long_term()` |
| 8.7 | 每日自动提炼 | ⚠️ | 代码存在但**未集成到 heartbeat/cron** 中自动执行 |
| 8.8 | 过时内容清理 | ✅ | `cleanup_old_daily()` |
| 8.9 | 跨会话连续性 | ⚠️ | Memory 存储于 `~/.openclaw/workspace/`，而 Agent 的 VFS memory.md 是独立副本，**两套系统未同步** |

**Bug #4: 双重记忆系统**

Agent 有两套独立的记忆:
1. `MemoryService` → `~/.openclaw/workspace/memory/` 和 `~/.openclaw/workspace/MEMORY.md`
2. Agent VFS → `/workspace/agent/memory.md` (通过 `_append_to_memory()`)

ChatService 的 `build_system_prompt()` 读取 VFS 路径的 memory.md（第219行），但 `memory_save` 工具通过 `AgentToolsService.memory_save()` 写入的是 `~/.openclaw/workspace/memory/`。**两套系统不互通**，Agent 保存的记忆不会出现在系统提示词中。

---

## 9. Heartbeat / Cron — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 9.1 | 定期健康检查 | ✅ | HeartbeatService 完整实现 |
| 9.2 | 远程服务器健康检查 | ✅ | LOCAL → REMOTE 回退 |
| 9.3 | check_cron_health | ✅ | `/api/v0.2/health/cron` 端点 |
| 9.4 | get_cron_error_summary | ✅ | 端点存在 |
| 9.5 | 自动化运维任务 | ✅ | 通过 heartbeat.md 配置 |
| 9.6 | heartbeat_check.sh v4 | ✅ | REMOTE_BACKEND_URL 支持 |

---

## 10. 权限与工作空间 — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 10.1 | FilePermission 表 | ✅ | user_id, file_path, permission, agent_hash |
| 10.2 | 权限类型 | ✅ | read, write, readwrite, none |
| 10.3 | 默认 readwrite | ✅ | `get_default_permission()` |
| 10.4 | 用户可限制权限 | ✅ | `grant_permission()` |
| 10.5 | Agent 可请求权限 | ✅ | `file_permission_ask()` 工具 |
| 10.6 | 用户私有工作空间 | ✅ | 基于 VFS + COS |
| 10.7 | 文件权限校验 | ✅ | `check_permission()` |

---

## 11. UI / Liquid Glass — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 11.1 | glass.css | ✅ | backdrop-filter: blur(40px) saturate(180%) |
| 11.2 | base.css | ✅ | |
| 11.3 | components.css | ✅ | |
| 11.4 | layouts.css | ✅ | |
| 11.5 | animations.css | ✅ | |
| 11.6 | themes.css | ✅ | |
| 11.7 | responsive.css | ✅ | |
| 11.8 | FeClaw 登录页 | ✅ | Liquid Glass 风格 |
| 11.9 | 聊天页 | ✅ | 流式响应 |
| 11.10 | 仪表盘 | ✅ | |
| 11.11 | 文件管理页 | ✅ | |
| 11.12 | 设置页 | ✅ | |
| 11.13 | 初始化页 | ✅ | |
| 11.14 | Platform 首页 | ✅ | |
| 11.15 | Platform 登录页 | ✅ | |
| 11.16 | Platform 注册页 | ✅ | |
| 11.17 | Platform 仪表盘 | ✅ | |
| 11.18 | Platform OAuth 授权页 | ✅ | Liquid Glass 风格 |

---

## 12. 图片去重 — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 12.1 | SHA256 hash + 文件大小去重 | ✅ | `VFSImageDeduplicationService` |
| 12.2 | Manifest 存储到 COS | ✅ | `.vfs_images_dedup/{user_id}/_manifest.json` |
| 12.3 | 清理过期记录 | ✅ | `cleanup_stale_records()` |
| 12.4 | 20 个测试用例 | ✅ | `test_vfs_image_dedup.py` |
| 12.5 | FeClaw Web 端集成 | ✅ | feclaw_chat_service.py |
| 12.6 | 微信端集成 | ✅ | wechat.py 图片下载 |

---

## 13. 沙箱与安全 — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 13.1 | SandboxManager | ✅ | subprocess 执行 Python 代码 |
| 13.2 | VFS 路径限制 | ✅ | `..` 路径遍历防护 |
| 13.3 | 权限校验 | ✅ | PermissionService |
| 13.4 | 无硬编码密码 | ⚠️ | `.env.example` 为空，实际 `.env` 可能含密钥 |

---

## 14. 部署配置 — ✅ 已实现

| # | 需求 | 状态 | 说明 |
|---|------|------|------|
| 14.1 | FastAPI (Python 3.12) | ✅ | |
| 14.2 | SQLite | ⚠️ | 使用 `sqlite3` 而不是 `better-sqlite3` (后者是 Node.js 包，需求描述可能有误) |
| 14.3 | 腾讯云 COS | ✅ | `cos-python-sdk-v5` |
| 14.4 | Uvicorn | ✅ | `nohup` + `disown` |
| 14.5 | .env 配置 | ✅ | pydantic-settings |
| 14.6 | Jinja2 | ✅ | 模板渲染 |

---

## 15. 旧版 v0.2 代码 — ⏭️ 不审查

按指令排除 `/home/lch/Projects/FirstEntrance/v0.2.1_z.ai/mini-services/backend/`。

---

## 修复优先级建议

### P0 — 阻断性 Bug（立即修复）

| # | 问题 | 文件 | 行号 |
|---|------|------|------|
| **Bug 1** | **JWT Secret 不匹配** — FeClaw 使用错误的 hardcoded secret 验证 Platform JWT | `FeClaw/services/oauth_service.py` | 107 |
| **Bug 4** | **双重记忆系统** — agent memory_save 工具写入 `~/.openclaw/workspace/memory/`，但 ChatService 读取 VFS 路径的 memory.md，记忆不互通 | `FeClaw/services/agent_tools_service.py` + `FeClaw/services/chat_service.py` | 239 + 219 |

### P1 — 重要问题（本周修复）

| # | 问题 | 文件 |
|---|------|------|
| **Bug 2** | JWKS 路径不符合规范 — `/oauth/jwks` → 缺少 `/.well-known/jwks.json` | `FirstEntrancePlatform/routers/oauth.py:335` |
| **Bug 3** | 非统一登录 — 旧 `/api/v0.2/user/login` 绕过 OAuth | `FeClaw/routers/user.py` |
| 缺失工具 | 5 个工具函数未实现: text_extract, text_summarize, text_translate, image_generate, html_render | 需新建实现 |
| 记忆自动提炼 | `promote_to_long_term()` 未集成到 heartbeat | `FeClaw/services/memory_service.py` |

### P2 — 改进建议（下个迭代）

| # | 问题 | 建议 |
|---|------|------|
| 平台注册 | Platform 注册被禁用 | 若产品需求是开放注册，解除 403 |
| 客户端动态注册 | OAuth client 硬编码 | 添加客户端注册 API + 数据库表 |
| Kimi LLM provider | Kimi 仅在搜索中使用 | 添加为独立 LLM provider |
| `_load_history()` | 为空实现 | 实现从 ChatHistory 表加载历史 |

---

## 统计摘要

- **总需求项**: ~95 个标记 [-] 项
- **✅ 已完整实现**: 78 个 (82%)
- **⚠️ 部分实现/有小问题**: 10 个 (11%)
- **❌ 未实现/有 Bug**: 7 个 (7%)
- **关键 Bug**: 4 个
- **缺失功能**: 5 个工具函数
- **架构问题**: 1 个 (双重记忆系统)
