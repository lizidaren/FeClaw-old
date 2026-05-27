# FeClaw 全面代码审计报告

- **日期**: 2026-05-27
- **审计范围**: FeClaw 全部代码（路由、服务、模型、工具、配置、文档）
- **方法**: 并行审计安全/API、LLM/数据层、架构/稳定性三个维度
- **发现问题**: 10 个 Critical, 28 个 High, 30+ 个 Medium, 15+ 个 Low

---

# 一、Critical 问题（必须立即修复）

## C1. 多个端点无认证保护

**位置**: `routers/sandbox.py:104-188`, `routers/workspace.py:130-159`

**描述**:
- `POST /api/sandbox/execute` 可执行任意 Python 代码，**零认证**。任何人可免费使用计算资源。
- `GET /api/workspace/{user_id}/memory/content` 接受任意 `user_id`，无认证，攻击者可枚举读取所有用户数据。
- `sandbox_status`、`sandbox_stop` 同样无认证。

**修复**: 添加 `get_current_user` 依赖注入，验证请求者身份。

## C2. VFS `/public/` 路径遍历漏洞

**位置**: `services/virtual_filesystem.py:243-252`

**描述**: `/public/` 路径解析时，subpath 直接从 URL 提取后拼接到 COS key，**未经过** `..` 遍历过滤。路径 `/public/../../agents/other-agent/workspace/secrets.md` 可访问任意 Agent 的文件。

**修复**: 在构造 COS key 前，对 subpath 应用 `..` 检测和拒绝逻辑。

## C3. SUBJECT_KEYWORDS 未定义导致运行时崩溃

**位置**: `utils/auth.py:163`

**描述**: `extract_subject_from_filename()` 引用 `settings.SUBJECT_KEYWORDS`，但该字段在 `config.py` 中**未定义**。调用此函数的任何代码路径将抛出 `AttributeError`，导致 500 错误。

**修复**: 在 config.py 中添加 `SUBJECT_KEYWORDS` 定义，或使用 `getattr(settings, 'SUBJECT_KEYWORDS', [])`。

## C4. FUSE `write()` 是空操作——静默数据丢失

**位置**: `services/vfs_fuse_daemon.py:980-981`

**描述**: FUSE 文件系统的 `write` 方法实现为 `pass`。用户/程序通过 FUSE 挂载点写入文件会"成功"但数据**永不持久化**，且无任何错误提示。

**修复**: 实现真正的写入逻辑，或至少返回 `OSError(errno.EROFS)` 表示只读。

## C5. SQLAlchemy 所有日志被静默屏蔽

**位置**: `main.py:18-28`

**描述**: `SQLFilter` 对 SQLAlchemy 所有日志返回 `False`，**包括连接池警告、超时错误、查询失败**。这意味着任何数据库问题在生产环境都完全不可见。

**修复**: 修改 filter 为只屏蔽 DEBUG 级别的 SQL 语句，保留 WARNING/ERROR。

## C6. 敏感信息泄露

**位置**: `.env` + `.env.swp`

**描述**:
- `.env` 包含所有生产 API key（DeepSeek, Zhipu, Doubao, Qwen, Kimi, Tencent COS secret, 搜索 API key）
- `.env.swp` vim 交换文件也存在于仓库中
- JWT secret 使用默认值 `feclaw_secret_key_change_in_production`

**修复**: 立即轮换所有 key；从 git 中移除 `.env` 和 `.env.swp`；确保 `.gitignore` 包含 `.env*`。

## C7. 默认 admin/test 密码 + 日志明文输出

**位置**: `main.py:81-113`

**描述**: 启动时自动创建 `admin`（密码 `admin`）和 `test`（密码 `test`）用户。密码在日志中明文输出，使用无盐 SHA-256 哈希。

**修复**: 移除自动创建默认用户；必须用 bcrypt/argon2 替代 SHA-256；绝不打印密码。

## C8. 静默 `except: pass` / `except Exception: pass`（20+ 处）

**位置**: 分布在整个代码库

**描述**: 以下位置静默吞掉所有异常，无任何日志记录：

| 文件 | 行号 |
|------|------|
| `main.py` | 176 |
| `routers/wechat.py` | 736, 922, 1010, 1037, 1054, 1080, 1096, 1119, 1633, 1814, 1858, 1880 |
| `services/agent_executor.py` | 246 |
| `services/sandbox/base.py` | 370, 795 |
| `services/workspace_service.py` | 240 |
| `services/cache_manager.py` | 176, 186, 197 |
| `services/vfs/paths.py` | 35, 40 |
| `services/tools/web_tools.py` | 159, 196, 331, 410 |
| ... 等 | |

**修复**: 每条都替换为具体异常类型 + 日志记录。

## C9. 裸 `except:` 捕获 SystemExit 和 KeyboardInterrupt

**位置**:
- `tests/stress_test.py:52, 205, 207`
- `services/scheduler_service.py:169`

**描述**: 裸 `except:` 捕获 `BaseException`，包括 `SystemExit` 和 `KeyboardInterrupt`，使进程无法被正常终止。

**修复**: 改为 `except Exception:`，或至少 `except (Exception, KeyboardInterrupt):` 后重新 `raise`。

## C10. WeChat 消息无去重

**位置**: `services/wechat_service.py:693-718`

**描述**: 收到消息时不检查 `msg_id` 是否已存在。如果 SDK 投递两次相同消息（长轮询/WebSocket 常见问题），消息将被保存和处理两次。

**修复**: 保存前检查 `WeChatMessage.msg_id` 唯一性。

---

# 二、High 问题（应尽快修复）

## H1. httpx Client 每次请求新建——无连接池

**位置**: `services/llm_service.py:153, 226, 307, 376, 452, 662, 729`

**描述**: 每个 LLM API 调用都创建新的 `httpx.AsyncClient`。一次 Agent 对话可能调用 50 轮工具，意味着 50 次全新的 TCP 握手。浪费资源，增加延迟。

**修复**: 使用共享 `httpx.AsyncClient` 实例，配置连接池（`max_connections=10, max_keepalive_connections=5`）。

## H2. LLM API 调用无重试逻辑

**位置**: 所有 `llm_service.py` provider 方法

**描述**: 429（限流）、502/503（网关错误）、超时时，错误直接传播到上层。Agent 对话中断，用户体验极差。

**修复**: 实现指数退避重试（max 3 次），捕获 `httpx.HTTPStatusError`（429/5xx）和 `httpx.TimeoutException`。

## H3. aiohttp Session 每次调用创建——无连接复用

**位置**: `services/wechat_service.py:134-148`

**描述**: `_get_session()` 每次都创建新的 `aiohttp.ClientSession` 和 `TCPConnector`。设置了 `keepalive_timeout=35` 但从不复用连接。

**修复**: 在 WeChatService 实例中缓存一个共享的 `aiohttp.ClientSession`。

## H4. WeChat `_save_message` 可能静默丢弃消息

**位置**: `services/wechat_service.py:940-1011`

**描述**: 保存消息时重新查询 binding。如果查询时 binding 已被删除（`db_binding is None`），消息被静默丢弃，无日志记录。

**修复**: 绑定不存在时应记录错误日志；避免重复查询 binding。

## H5. 同步 StorageService 阻塞 async 事件循环

**位置**: `services/storage_service.py` 全部方法

**描述**: 所有 COS 操作（upload/download/list/delete）是同步的，调用自 async 路由处理器。每次 COS 调用阻塞整个事件循环，大量文件操作时延迟急剧上升。

**修复**: 将所有 COS 调用封装到 `asyncio.to_thread()` 中，或将 StorageService 改为异步。

## H6. `time.sleep(5)` 在 async 上下文中阻塞事件循环

**位置**: `services/wechat_service.py:582`

**描述**: SDK 线程中的 `time.sleep(5)` 在 async 服务中运行，阻塞整个事件循环 5 秒，冻结所有其他操作。

**修复**: 使用 `asyncio.sleep(5)`。

## H7. `time.sleep()` 在 rate_limiter 中阻塞事件循环

**位置**: `services/rate_limiter.py:60`

**描述**: `TokenBucket.consume()` 使用 `time.sleep(min(wait, 0.1))` 同步等待，阻塞事件循环。

**修复**: 使用 `await asyncio.sleep()`。

## H8. Fire-and-Forget `asyncio.create_task` 可能泄露（15+ 处）

**位置**:
| 文件 | 行号 | 任务 |
|------|------|------|
| `routers/wechat.py` | 1094, 1126, 1161, 1662 | describe_image, send_typing |
| `services/llm_service.py` | 578, 660, 723 | _record_stat |
| `services/virtual_filesystem.py` | 1205, 1240, 1711 | _async_index_file |
| `services/wechat_service.py` | 894, 1099 | _do_pre, _on_error |
| `services/tools/web_tools.py` | 617, 618 | search tasks |

**描述**: 这些任务创建后未被追踪或取消。如果父请求/连接结束，任务成为孤儿，异常被静默丢弃。

**修复**: 使用 `asyncio.TaskGroup` 或维护 task 列表，在连接关闭时取消。

## H9. MAX_TOOL_ROUNDS = 50

**位置**: `services/agent_executor.py:191`

**描述**: 允许 50 轮工具调用。每轮 5+ 秒，用户可能等待数分钟。LLM 成本极高。

**修复**: 降低到 10-15，或增加累积时间限制。

## H10. 工具 Schema 缺少参数描述

**位置**: `services/tool_registry.py:47-48`

**描述**: 生成的 OpenAI function calling schema 中，参数只有 `type` 和 `default`，没有 `description`。模型完全不知道每个参数应该填什么，是导致幻觉的**重要原因之一**。

**修复**: 从 docstring 解析参数描述，或为 `@tool` 装饰器添加 `param_descriptions` 参数。

## H11. Bash 工具黑名单可绕过

**位置**: `services/tools/bash_tools.py:20-25`

**描述**: `DENIED_PATTERNS = ["rm -rf", "dd ", "mkfs"]` 是基于字符串匹配的黑名单，极易绕过：
- `rm -r -f` / `/bin/rm -rf`
- `find / -delete`
- 用变量避开匹配

**修复**: 替换为白名单机制（只允许特定安全命令），始终在沙箱中执行。

## H12. Subagent 禁用工具可被 bash 绕过

**位置**: `services/agent_executor.py:27-36`

**描述**: `SUBAGENT_BLOCKED_TOOLS` 禁止了 `file_write`、`file_delete`，但 subagent 可以使用 `bash` 工具执行 `echo "data" > file`、`rm file` 等任意文件操作。

**修复**: 也将 `bash`、`python_background` 加入 subagent 禁用列表，或将 subagent bash 路由到受限沙箱。

## H13. 上下文压缩可能丢失工具调用结果

**位置**: `services/message_compactor.py:119-175`

**描述**: `l2_shear()` 方法对 `tool_call_id` 去重。如果两个工具调用拥有相同 ID（`llm_service.py:809` 用简单计数器生成），第二个结果被丢弃。

**修复**: 使用 UUID 确保 tool_call_id 唯一；压缩时保留所有工具调用-结果对。

## H14. SmartRouter 预取数据可能污染上下文

**位置**: `services/agent_executor.py:311-315`

**描述**: Prefetch 结果作为 `user` 消息注入，带 `[系统预取数据]` 标签。SR 小模型可能预取无关数据，主模型可能被误导。

**修复**: 注入时标记为低优先级（`仅供参考的预取数据`）；增加 prefecth 相关性校验。

## H15. 数据库模型缺少外键约束

**位置**: `models/database.py` 多处

**描述**: `UserWorkspace`、`FilePermission`、`AgentUsageLog`、`ScheduledTask`、`UserPoints`、`StaticSite` 的 `user_id` 字段均无 `ForeignKey`，类型为 `String(32)` 而非 `Integer`（与 `User.id` 不一致）。

**修复**: 统一所有 `user_id` 为 `Integer` + `ForeignKey("users.id")`，至少加索引。

## H16. 会话消息存储为 JSON 大字段

**位置**: `models/database.py:192`

**描述**: `ConversationSession.messages` 是 `Text` 列，存储整个会话的 JSON。长会话可能数 MB，每次加载需全量反序列化。

**修复**: 建立独立的 `SessionMessages` 表，一行一条消息。

## H17. `_save_conversation` 丢失工具调用数据

**位置**: `services/chat_service.py:458-513`

**描述**: 只保存 `user_input` 和 `response` 文本，不保存工具调用、工具结果、图片消息。历史加载时模型看不到过去的工具使用。

**修复**: 保存完整的消息列表（包括 tool calls 和 tool results）。

## H18. WeChat 服务启动时顺序阻塞

**位置**: `services/wechat_service.py:386-407`

**描述**: `restore_all_polling` 对每个活跃 binding 顺序调用 `start_polling()`。如果 binding 多或某个 `start_polling()` 慢，启动显著延迟。

**修复**: 使用 `asyncio.gather` 并发启动，每个有 timeout。

## H19. 启动中间异常导致 FUSE 挂载点残留

**位置**: `main.py:138-157`

**描述**: FUSE 挂载后如果后续初始化失败（如 WeChat），`yield` 不到达，`unmount_fuse()` 不被调用。挂载点成为孤儿。

**修复**: 在 try/except 中捕获异常并清理 FUSE。

## H20. Seccomp BPF 仅支持 x86_64

**位置**: `services/sandbox/base.py`

**描述**: Seccomp BPF 使用 x86_64 系统调用号。在 ARM64（Apple Silicon / AWS Graviton）上完全不生效，安全机制静默失效。

**修复**: 检测架构并选择对应的系统调用表，或至少记录警告。

## H21. 错误信息向用户泄露内部细节

**位置**: 多处路由 `except Exception as e: detail=str(e)`

**描述**: 返回 `str(e)` 向客户端暴露内部路径、SQL 语句、网络地址。安全意识不足。

**修复**: 所有面向用户的错误消息使用通用文本，详细错误只记录到日志。

## H22. FUSE 卸载失败静默吞掉

**位置**: `main.py:176`

**描述**: `except Exception: pass` 吞掉 FUSE 卸载失败。挂载点残留但无感知。

**修复**: 至少记录错误日志。

## H23. OAuth State 存储在进程内存

**位置**: `routers/oauth.py:26-27`

**描述**: 注释已标注"多 worker 部署需迁移到 Redis/DB"。4 worker 部署时 ~75% OAuth 登录会失败。

**修复**: 迁移到 Redis 或数据库共享存储。

## H24. 无速率限制

**位置**: 全局（`rate_limiter.py` 实现了 TokenBucket 但从未使用）

**描述**: 注册、登录、沙箱执行、OAuth 回调、聊天流均无限频。可被暴力破解或资源滥用。

**修复**: 为关键端点添加速率限制中间件。

## H25. 弱密码哈希（SHA-256 无盐）

**位置**: `utils/auth.py:31-39`

**描述**: 代码注释明确标注 "TODO: migrate to bcrypt"。SHA-256 单次哈希可被 GPU 以数十亿次/秒暴力破解。

**修复**: 迁移到 bcrypt 或 argon2。

## H26. JWT 安全缺陷

**位置**: `config.py:20`, `routers/oauth.py:187`, `services/totp_service.py:24-25`

**描述**:
- JWT secret 使用硬编码默认值
- OAuth 回调在 URL query string 中返回 JWT（暴露于日志/历史/Referer）
- TOTP 验证窗口 10 个（5 分钟），JWT 14 天有效

**修复**: 强制设置 JWT_SECRET；用 HTTP-only cookie 替代 URL 传 token；缩短 TOTP JWT 有效期。

## H27. WebSocket Token 可通过 URL Query 传递

**位置**: `routers/feclaw_chat.py:157`

**描述**: WebSocket 连接 token 可作为 URL 参数传递，此 token 会在日志/Referer 中泄露。

**修复**: 移除 query parameter fallback，只接受 `Authorization` header。

## H28. X-Forwarded-Host 信任主机头注入

**位置**: `routers/feclaw_domain.py:65-71`

**描述**: 信任 `X-Forwarded-Host` 头来确定域路由。如果反向代理未正确覆盖此头，攻击者可注入任意 Host。

**修复**: 验证 Host 匹配已知域名模式，使用 TrustedHostMiddleware。

---

# 三、Medium 问题

## M1. `chat_with_tools` 硬编码 DeepSeek provider

**位置**: `services/llm_service.py:642-643`

`chat_with_tools()` 和 `chat_with_tools_stream()` 默认 provider 硬编码为 `"deepseek"`，忽略 `settings.AGENT_LLM_PROVIDER`。

## M2. Provider SSE 解析不一致

**位置**: `services/llm_service.py:162 vs 738`

`chat()` 各方法用 `aiter_lines()` 逐行解析 SSE，`chat_with_tools_stream()` 用字节级 `_parse_sse_events()` 解析。前者可能漏事件。

## M3. 工具错误返回格式不一致

**位置**: `file_ops.py` / `web_tools.py` / `bash_tools.py`

三种错误格式：`"Error: ..."`、`"未找到..."`、`"(文件不存在...)"`。熔断器只检测 `"Error:"` 前缀。

## M4. `end_conversation` 无确认删除

**位置**: `services/tools/session_tools.py:199-208`

直接 `DELETE` 所有微信消息。误调用后不可恢复。

## M5. 熔断器跨工具计数

**位置**: `services/agent_executor.py:466-473`

3 次连续错误熔断，但不同工具的错误合并计数。工具 A 失败 1 次 + 工具 B 失败 1 次 + 工具 A 再失败 1 次 = 熔断。

## M6. SR 模型速度问题

**位置**: `services/smart_router.py:19-20`

VL 模型 `qwen3.6-35b-a3b` TTFB 1.3s，完整 SR 调用 2-4s。用户在等待主模型前还要等待 SR。

## M7. `datetime.utcnow` vs `datetime.now` 不一致

**位置**: `models/database.py:50, 220`

大部分使用 `utcnow`，但 `ScheduledTask.created_at` 使用 `now`（本地时间）。

## M8. 数据库索引缺失

**位置**: `models/database.py`

- `AgentProfile` 无 `(user_id, hash)` 复合索引
- `WeChatMessage` 无 `binding_id` 索引
- `ChatHistory` 无 `(user_id, agent_hash, created_at)` 索引

## M9. 缺少级联删除

**位置**: 全部 relationship 定义

删除 User 后，ChatHistory、UploadedFile、WeChatBinding 等表留下孤儿记录。

## M10. SQLite 用于生产

**位置**: `models/database.py:24-30`

`check_same_thread=False` + 无连接池配置。并发写入时可能 `database is locked`。

## M11. VFS config 路径可读任意配置

**位置**: `services/virtual_filesystem.py:237-241`

`/config/` 路径映射到 `__CONFIG__:` 前缀，可能暴露 LLM API key 等敏感配置。

## M12. Share 路由硬编码 user_id=2

**位置**: `routers/share.py:60`

`feclaw/user_workspaces/2/workspace` 硬编码为 fallback。

## M13. WeChat Token 刷新不自动

**位置**: `services/wechat_service.py:1296`

消息发送失败时（过期 token），不自动刷新。只记录错误。

## M14. 聊天历史只保存文本

**位置**: `services/chat_service.py:458-513`

工具调用、结果、图片消息均不保存。加载历史时信息残缺。

## M15. OAuth 登出不撤销 JWT

**位置**: `routers/oauth.py:243-257`

只删 cookie，JWT 仍然有效直到过期（最长 7 天）。

## M16. JWT 库混用

**位置**: `utils/auth.py` vs `services/totp_service.py`

分别使用 `python-jose` 和 `PyJWT`，API 不同。

## M17. CORS 允许所有方法和头

**位置**: `main.py:189-196`

## M18. 无 API 版本化

所有端点无 `/v1/` 前缀，无法演进。

## M19. 错误响应格式不一致

3 种格式：`{"detail": "..."}`、`{"status": "unauthorized"}`、`{"status": "error", "message": "..."}`。

## M20. WebSocket 持有 DB session 全过程

**位置**: `routers/feclaw_chat.py:171`

连接期间始终占用一个数据库连接。

## M21. SessionLocal 直接使用而非 FastAPI Depends

多个路由直接 `db = SessionLocal()` 而非通过 `get_db()` 依赖注入。

## M22. `_save_conversation` 重复压缩逻辑

**位置**: `services/chat_service.py:470-485`

ChatService 和 AgentExecutor 各有一套压缩逻辑，独立运行可能冲突。

## M23. OAuth `_oauth_enabled` 下划线前缀

**位置**: `config.py:62`

Pydantic 中下划线前缀字段不能从 `.env` 设置，属性 `OAUTH_ENABLED` 从未被调用。

## M24. config.py 中 15+ 设置从未使用

包括 `MYSQL_*`（使用 `DATABASE_URL` 代替）、`KIMI_BASE_URL`、`DOUBAO_SEEDREAM_MODEL` 等。

## M25. 多个设置通过 `os.getenv` 绕过 Settings 模型

`QWEN_VL_KEY`、`INFINI_API_KEY`、`FECLAW_DEBUG_PICKLE` 等通过 `os.getenv` 读取，不在 config.py 中定义。

## M26. 硬编码 `/tmp/` 路径 8 处

无清理机制，长期运行磁盘空间累积。

## M27. DEBUG 默认为 True

**位置**: `config.py:17` + `models/database.py:22, 29`

`echo=settings.DEBUG` 输出所有 SQL（含敏感数据）。

## M28. 循环导入

`models/database.py` ← `models/agent_profile.py` ← `models/database.py`

---

# 四、Low 问题

- L1. Token 估算粗粒度（中文×1.5 + 其他÷4），工具 JSON 估算不准
- L2. `_extract_balanced_json` 使用动态 `__import__("re")`
- L3. `_image_description in c` 子串匹配可能误触发
- L4. ChatHistory channel 字段未设置
- L5. WeChat 单例模式非标准
- L6. WebSocket 心跳用 JSON 而非标准 ping/pong
- L7. `routers/__init__.py` 路由列表过时
- L8. Debug 端点仅 IP 检查（代理后失效）
- L9. `chat_with_tools` provider 参数拼写错误："disbled" vs "disabled"
- L10. 工具 `conclusion_patterns` 正则永不匹配多行
- L11. SDK `IncomingMessage` 分支疑似死代码
- L12. SQLite sandbox token DB 多 worker 共享
- L13. image_processing.md 中"规则3️⃣"多了一个反括号
- L14. `router/__init__.py` 缺少 5 个路由模块
- L15. 硬编码 User-Agent `Mozilla/5.0 (Windows NT 10.0; ...)` 可能过时

---

# 五、不符合业界惯例的设计

| 问题 | 说明 |
|------|------|
| **全局 `except: pass`** | 业界公认的反模式。必须记录日志 |
| **同步 I/O 在 async 函数中** | FastAPI 项目中应全部异步 |
| **无重试/无连接池** | 微服务网关必备 |
| **密码 SHA-256** | 业界标准 bcrypt/argon2 |
| **进程内存存 OAuth state** | 多 worker 部署必须共享存储 |
| **无 API 版本化** | 任何 API 项目需要 |
| **无级联删除** | 数据完整性基础 |
| **JWT 无黑名单** | 安全基本要求 |
| **FUSE write 空实现** | 数据完整性严重缺陷 |
| **SQLAlchemy 日志全屏蔽** | 运维基本要求 |

---

# 六、按模块的修复优先级

## 立即修复（本周）
1. C1: 沙箱/工作区端点加认证
6. C6: 轮换 API key，清理 .env
7. C7: 移除默认密码，迁移 bcrypt
5. C5: 修复 SQLAlchemy 日志过滤
8. C8/C9: 清理所有 `except: pass`

## 短期修复（2 周）
2. C2: 修复 VFS 路径遍历
3. C3: 修复 SUBJECT_KEYWORDS
4. C4: 修复 FUSE write()
10. C10: WeChat 消息去重
11-28: 大部分 High 问题（H1-H28）

## 中期改进（1 个月）
- 统一工具错误格式
- 实现 API 版本化
- 修复数据库模型和外键
- 添加速率限制
- 实现 LLM 连接池和重试

## 长期优化
- 迁移到 async StorageService
- 统一 JWT 处理
- 上下文压缩重构
- 迁移 docs 与代码不一致的内容
