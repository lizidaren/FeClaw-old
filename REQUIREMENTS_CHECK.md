# FeClaw + FirstEntrancePlatform 完整需求文档

> 用于 Claude Code 代码审查的标准对照文档
> 生成日期: 2026-05-12

---

## 1. 统一认证系统 (Unified OAuth)

### 架构
- **FirstEntrancePlatform** 作为 OAuth Provider（授权服务器）
- **FeClaw** 作为 OAuth Client（第三方应用）
- 用户只需要在 Platform 注册一个账号，所有子系统共享

### Platform 侧需求
- [-] 用户注册/登录（用户名 + 密码，bcrypt 哈希）
- [-] OAuth2 authorization code grant 流程
- [-] 客户端注册（client_id, client_secret, redirect_uri）
- [-] 授权码生成与验证（一次性的 authorization_code）
- [-] Access token 生成与验证（JWT）
- [-] JWKS 端点（`/.well-known/jwks.json`）
- [-] Liquid Glass 风格的授权页面（`/oauth/authorize`）
- [-] JWT 密钥对（private.pem / public.pem）

### FeClaw 侧需求
- [-] 统一的 OAuth Login 入口（替代原有独立的 auth/login）
- [-] Authorization code → Token exchange
- [-] JWT 验证与刷新
- [-] Session 管理（登录状态持久化）
- [-] 用户信息获取（`/api/user/me`）

---

## 2. Agent 创建与初始化

### 数据结构
- [-] AgentProfile 表：存储 agent_hash, name, model, personality, tools 配置
- [-] Agent 模板系统：identity.md, memory.md, soul.md, user.md 模板文件
- [-] agent_profiles/ 目录：每个 Agent 一个目录，包含 config.json, persona.md, tools.json

### 初始化流程
- [-] 用户首次登录 → 自动创建默认 Agent
- [-] 工具列表自动配置（基于模板 + 权限）
- [-] Agent 配置可修改（model, personality 等）
- [-] 支持多 Agent（预留扩展）

### 关键文件
- `models/agent_profile.py` — AgentProfile 模型
- `services/agent_init_service.py` — 初始化服务
- `agent_templates/` — 模板文件
- `agent_profiles/` — 实际配置

---

## 3. 网页聊天渠道

### 路由设计
```
{hash}.feclaw.chat/            → 主页（登录/初始化）
{hash}.feclaw.chat/chat/       → 聊天页面（需 JWT）
{hash}.feclaw.chat/files/      → 文件管理（需 JWT）
{hash}.feclaw.chat/initialize  → 初始化页面（TOTP）
```

### 聊天功能
- [-] 流式响应（SSE，逐字输出）
- [-] 工具调用结果显示
- [-] 多轮对话（对话历史管理）
- [-] 会话管理（新会话/继续会话）
- [-] 对话历史保存（数据库）

### 文件管理
- [-] 文件列表（VFS 路径）
- [-] 文件上传/下载/删除
- [-] 权限控制

### TOTP 鉴权
- [-] RFC 6238 算法
- [-] 30 秒窗口，5 分钟宽限
- [-] JWT 有效期 14 天
- [-] Agent 级绑定（非用户级）

---

## 4. 微信渠道

### 功能要求
- [-] 微信消息接收/发送（通过 iLink 协议）
- [-] 文字消息处理（送 LLM 回复）
- [-] 图片消息处理（下载 → VLM 分析 → LLM 回复）
- [-] 消息记录存储（wechat_messages 表，按 agent_hash 隔离）

### 协议实现
- `services/wechatbot_sdk/` — 完整 iLink 协议实现
  - `protocol.py` — 消息构建（build_text_message 等）
  - `client.py` — HTTP 客户端
  - `auth.py` — 凭证管理
  - `crypto.py` — 加解密
  - `types.py` — 类型定义
  - `errors.py` — 错误处理

### 认证凭证
- [-] 持久化到数据库 WeChatBinding 表（ilink_token JSON 字段）
- [-] 重启后从数据库恢复（不依赖内存状态）
- [-] iLink API 认证：Authorization Bearer + AuthorizationType + X-WECHAT-UIN

### 消息隔离（架构债务修复）
- [x] ~~WeChatMessage 按 agent_hash 隔离（2026-05-10 已修复）~~
- [-] end_conversation 按 Agent 更新 session_reset_at

---

## 5. Agent 引擎核心

### LLM 服务
- [-] 多模型支持（Doubao, DeepSeek, GLM, Kimi 等）
- [-] 流式调用（chat_with_tools_stream）
- [-] 非流式调用（chat_with_tools）
- [-] 工具调用（tool_calls 支持）
- [-] 可配置的超时时间

### 系统提示词
- [-] Agent 身份（persona）
- [-] 可用工具列表
- [-] 用户信息
- [-] VFS 工作空间路径
- [-] 记忆上下文注入

### 消息压缩 (MessageCompactor)
- [-] L2: 历史剪裁（删除过期旧消息）
- [-] L3: 微压缩（摘要合并）
- [-] L4: 上下文崩溃（分组压缩）
- [-] pre_compact_memory_save（压缩前保存记忆）
- [-] 41 个测试用例覆盖

---

## 6. 工具调用系统

### VFS 虚拟文件系统
- [-] 类 Linux 命令：ls, cd, pwd, cat, head, tail, echo, grep, find
- [-] 文件操作：touch, mkdir, rm, rmdir, cp, mv
- [-] 元数据：wc, stat, sort, uniq, cut, diff, date
- [-] 命令链：; && ||
- [-] VFS AST 解析器（parser.py + ast.py）
- [-] 基于 tokens 的语法分析（tokens.py）
- [-] 内置命令注册表（registry.py）
- [-] 执行器（executor.py）
- [-] COS 做持久化（/workspace/ 映射到 COS bucket）

### 公共数据空间 /public/
- [-] 所有 Agent 共享的只读目录
- [-] 公共系统提示词
- [-] 公共知识库

### 联网搜索
- [-] L1: 腾讯搜狗搜索 API（轻量，30s 超时）
- [-] L2: Kimi 搜索（中等，60s 超时，LLM 总结）
- [-] L3: 百度千帆深度搜索（研究级，90s 超时）
- [-] 缓存机制（MD5 key, 300s TTL, 200 条容量）
- [-] 降级机制（L3→L2→L1→Bing CN fallback）
- [-] Bing CN 备选（API-free fallback）
- [-] 级别自动选择（auto: 按查询长度）

### 图片处理
- [-] 图片去重（SHA256 hash + 文件大小）
- [-] 图片保存到 VFS
- [-] COS 持久化
- [-] 去重 manifest 管理（.vfs_images_dedup/）

### 其他工具
- [-] spawn_subagent（超时/重试/统计/摘要）
- [-] file_permission_ask/grant/list
- [-] memory_save
- [-] web_search / multi_web_search
- [-] text_extract OCR
- [-] text_summarize
- [-] text_translate
- [-] image_generate（火山引擎 Doubao Seedream 5.0）
- [-] html_render

---

## 7. 静态网站托管服务

### 域名
- `{subdomain}.site.firstentrance.net`
- 支持自定义 CNAME 域名

### 数据模型
- [-] StaticSite 表（user_id, subdomain, root_path, status, custom_cname, cname_verified）
- [-] StaticSiteUsage 表（访问统计）
- [-] StaticSiteVisitLog 表（访问日志）

### API
- [-] CRUD 站点管理
- [-] 文件上传/删除/列表
- [-] 访问统计（visit_count, bandwidth, unique_ips）
- [-] CNAME 验证（dnspython DNS 查询）
- [-] 公开访问路由（子域名解析 → COS 文件服务）

### 功能
- [-] 支持 30+ MIME 类型
- [-] 默认首页（index.html）
- [-] SPA 支持（自动 .html 后缀）
- [-] 自定义 404 页面
- [-] 访问统计自动记录

---

## 8. 记忆与持久化系统

### 每日记忆
- [-] memory/YYYY-MM-DD.md 格式
- [-] Slot 编号（[Slot1] - [SlotN]）
- [-] 工作日志记录
- [-] 决策记录

### 长期记忆
- [-] MEMORY.md 格式（索引 + 主题章节）
- [-] 提炼规则：重要的技术决策、bug 修复、新功能
- [-] 系统心跳记录

### 记忆维护
- [-] 每日自动提炼（heartbeat/cron）
- [-] MEMORY.md 过时内容清理
- [-] 跨会话连续性（每次启动读取 MEMORY.md）

---

## 9. Heartbeat / Cron

### 功能
- [-] 定期检查后端健康状态
- [-] 远程服务器健康检查（回退到 LOCAL → REMOTE）
- [-] Cron 任务健康检测（check_cron_health）
- [-] Cron 错误摘要（get_cron_error_summary）
- [-] 自动化运维任务

### 部署脚本
- [` heartbeat_check.sh` — 心跳检查脚本（v4，支持 REMOTE_BACKEND_URL）

---

## 10. 权限与工作空间

### 文件权限系统
- [-] FilePermission 表（user_id, file_path, permission）
- [-] 权限类型：read, write, readwrite, none
- [-] 默认为 readwrite
- [-] 用户可以限制特定文件为 readonly 或 none
- [-] Agent 可以主动请求权限（file_permission_ask）

### Workspace
- [-] 用户私有工作空间
- [-] 基于 VFS 的文件管理
- [-] 文件权限校验

---

## 11. UI / Liquid Glass 设计系统

### CSS 组件
- [-] glass.css — 液态玻璃效果
  - backdrop-filter: blur(40px) saturate(180%)
  - 渐变边框
  - 阴影系统（box-shadow）
- [-] base.css — 基础样式
- [-] components.css — 组件样式
- [-] layouts.css — 布局
- [-] animations.css — 动画
- [-] themes.css — 主题变量
- [-] responsive.css — 响应式

### 页面（FeClaw）
- [-] 登录页（Liquid Glass 风格）
- [-] 聊天页（流式响应）
- [-] 仪表盘
- [-] 文件管理页
- [-] 设置页
- [-] 初始化页

### 页面（Platform）
- [-] 首页
- [-] 登录页
- [-] 注册页
- [-] 仪表盘
- [-] OAuth 授权页（Liquid Glass 风格）

---

## 12. 图片去重服务

### 功能
- [-] SHA256 hash + 文件大小去重
- [-] Manifest 存储到 COS（.vfs_images_dedup/{user_id}/_manifest.json）
- [-] 清理过期记录（cleanup_stale_records）
- [-] 20 个测试用例覆盖

### 集成
- [-] FeClaw Web 端：feclaw_chat_service.py
- [-] 微信端：wechat.py 的图片下载

---

## 13. 沙箱与安全

- [-] SandboxManager — 文件操作沙箱
- [-] VFS 路径限制（不能逃逸到系统目录）
- [-] 权限校验
- [-] SSH/部署安全（不硬编码密码）

---

## 14. 部署配置

- [-] FastAPI (Python 3.12)
- [-] SQLite 数据库（better-sqlite3 + SQLAlchemy）
- [-] 腾讯云 COS 对象存储
- [-] Uvicorn 启动（nohup + disown）
- [-] .env 配置管理
- [-] UVICORN_LOOP=asyncio（兼容 nest_asyncio）
- [-] Jinja2 模板渲染

---

## 15. 旧版 v0.2 代码

> 位于 `/home/lch/Projects/FirstEntrance/v0.2.1_z.ai/mini-services/backend/`

- [-] 错题识别 Pipeline（VLM + DeepSeek + post-processing）
- [-] 动画生成工具流
- [-] MinerU 文档解析
