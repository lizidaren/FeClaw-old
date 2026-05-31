# FeClaw 多 Worker 兼容性审计报告

> 审计日期：2026-05-31
> 审计范围：全项目 `.py` 文件
> 当前部署：`uvicorn main:app` (单 worker)
> 目标部署：多 worker (`uvicorn --workers N` 或 gunicorn)

## 总体结论

**当前代码无法直接多 worker 部署。** 至少有 4 个 P0 级阻断问题（必崩/数据损坏），8 个 P1 级功能问题。核心矛盾在于：

1. SQLite 不支持并发写入（无 WAL 模式）
2. 进程级单例/全局状态在 FastAPI `lifespan` 中初始化，多 worker 下行为不可预期
3. FUSE 挂载点只能被一个进程独占

**建议优先级：先迁移到 MySQL/PostgreSQL + Redis，再拆分后台服务为独立进程，最后开启多 worker。**

---

## P0 — 多 worker 下必然崩溃或数据损坏

| 优先级 | 文件 | 行号 | 问题 | 影响 | 建议修复方向 |
|:------:|:----|:----:|:----|:----|:----------|
| **P0** | `models/database.py` | 25-29 | **SQLite 未启用 WAL 模式**。默认 journal_mode=DELETE，写操作会锁整个数据库。多 worker 并发写入必然触发 `database is locked` 错误。虽然配置了 `check_same_thread=False`，但这只解决了单进程多线程问题，不解决多进程并发写。 | 宕机级别。任何并发 `db.commit()` 都会失败。 | ① 启用 WAL：`conn.execute("PRAGMA journal_mode=WAL")` 作为快速止血；② 长期迁移到 MySQL（`config.py` 已有预留配置，`USE_MYSQL=False`） |
| **P0** | `main.py` | 144-166 | **每个 worker 都尝试挂载 FUSE**。FUSE 挂载点 `/tmp/feclaw-fuse`（`config.py:147`）只能被一个进程独占。Worker 2+ 的 `pyfuse3.mount()` 会失败或导致第一个挂载点异常。 | 宕机级别。第 2 个 worker 启动即崩溃（`FUSE_AUTO_FALLBACK=False` 时）或功能退化。 | ① FUSE 守护进程从 FastAPI 进程中剥离为独立守护进程（推荐）；② 或设置 `FUSE_ENABLED=False` + `FUSE_AUTO_FALLBACK=True` 全部退化到仿真模式 |
| **P0** | `main.py` | 68-86 | **数据库 Schema 迁移在每个 worker 启动时无协调执行**。`ALTER TABLE`、`PRAGMA table_info` 等 DDL 操作在 `lifespan` 中直接对 `engine.connect()` 执行。多 worker 同时执行 DDL 可能：锁冲突、重复添加列报错、数据损坏。 | 宕机级别。多 worker 同时 DDL 可导致 SQLite 文件损坏。 | ① 迁移逻辑移到独立脚本，不在应用启动时运行；② 如必须启动时执行，用文件锁（如 `fcntl.lockf`）串行化；③ 迁移到 MySQL 后用 Alembic 等标准迁移工具 |
| **P0** | `main.py` | 88-121 | **lifespan 启动时创建默认用户（admin/test）无并发保护**。每个 worker 都检查 `User` 表并尝试创建 admin/test 用户。虽有 `db.query().first()` 检查，但多进程同时到达时仍有 race window，SQLite 唯一约束冲突会导致某个 worker 启动失败。 | 宕机级别。用户已存在时的 INSERT 冲突导致 worker 崩溃。 | ① 用户初始化移到独立脚本；② 或使用 `INSERT OR IGNORE` 语义（SQLite 支持 `ON CONFLICT DO NOTHING`，但需 SQLAlchemy 对应写法） |

---

## P1 — 功能异常或结果不一致

| 优先级 | 文件 | 行号 | 问题 | 影响 | 建议修复方向 |
|:------:|:----|:----:|:----|:----|:----------|
| **P1** | `routers/oauth.py` | 27 | **OAuth state 存储在进程内存**。`oauth_states: Dict[str, dict] = {}` 是模块级字典。用户从 worker 1 发起登录（`/api/oauth/login`），Platform 回调 `/api/oauth/callback` 可能被负载均衡路由到 worker 2，worker 2 找不到该 state，返回 `400 Invalid state`。代码已有 TODO 注释。 | 功能异常。OAuth 登录在多 worker 下不可用。 | ① 迁移到 Redis（`state` → redis，TTL=600s）；② 或迁移到数据库表 `oauth_states`；③ 临时方案：负载均衡配置 sticky session（不可靠） |
| **P1** | `services/wechat_service.py` | 43-51, 1643 | **WeChatService 进程级单例 + polling 状态**。`WeChatService.__new__` 实现线程安全单例但仅是进程级。每个 worker 有独立的 `_polling_tasks`、`_polling_running`、`_user_clients` 等字典。多个 worker 对同一用户启动多个 polling loop，导致：重复消息推送、SDK token 争抢、消息状态不一致。 | 功能异常。微信消息重复推送，token 失效风险。 | ① WeChat polling 从 API 进程中剥离为独立服务（推荐）；② 或使用 Redis 分布式锁确保只有一个 worker 执行 polling；③ 或部署时固定只有 1 个 worker（退化方案） |
| **P1** | `routers/wechat.py` | 687-688 | **WeChat 图片待处理缓存（`_PENDING_IMAGE_CACHE`）进程隔离**。微信图片先于文字到达时缓存在进程内存。用户图片发到 worker 1，文字发到 worker 2，worker 2 找不到缓存的图片信息，上下文丢失。 | 功能异常。微信图片+文字混合消息处理失败。 | ① 待处理状态存入 Redis；② 或图片描述直接写入消息上下文而非依赖内存缓存跨请求匹配 |
| **P1** | `services/scheduler_service.py` | 22-23 | **APScheduler 在每个 worker 独立运行**。`_scheduler` 是模块级全局变量。`main.py` lifespan 启动 scheduler 后，每个 worker 都会创建自己的 `AsyncIOScheduler` 并添加所有定时任务。4 个 worker = 4 次重复执行同一任务。 | 功能异常。定时提醒重复推送 4 次，任务重复执行。 | ① 使用 Redis + Redis-based 的调度器（如 `apscheduler-redis`）；② 或 scheduler 剥离为独立单实例服务；③ 或使用 DB 行级锁确保 task 只被一个 worker pickup |
| **P1** | `services/sandbox/concurrency.py` | 108-111 | **Sandbox 全局并发限制器 `_global_concurrency_limiter` 进程隔离**。配置 `SANDBOX_MAX_CONCURRENT=5`，但 4 个 worker 各有独立计数器，实际最大并发可达 20。 | 功能异常。沙箱并发限制失效，可能导致资源耗尽。 | ① 并发计数迁移到 Redis（`INCR`/`DECR`）；② 或使用 SQLite token DB 扩展为并发槽位表；③ 或 sandbox 执行剥离为独立 worker pool |
| **P1** | `services/vfs_fuse_daemon.py` | 1059-1112 | **`_SANDBOX_FUSE_REGISTRY` 模块级字典进程隔离**。Sandbox FUSE 注册/活跃追踪/清理全部基于进程内存。Worker 1 注册的 FUSE worker 2 不可见，worker 2 的清理逻辑无法清理 worker 1 创建的 FUSE 实例。 | 功能异常。FUSE 资源泄漏，孤儿挂载点无法清理。 | ① FUSE 注册表迁移到共享存储（SQLite/Redis）；② 或 FUSE 管理剥离为独立服务 |
| **P1** | `services/vfs_fuse_daemon.py` | 1037-1042 | **`_SANDBOX_FUSE_REGISTRY` — 同上条目细化**。`register_sandbox_fuse()` 和 `cleanup_stale_fuses()` 是模块级函数，操作进程内 `_SANDBOX_FUSE_REGISTRY`。 | 同上 | 同上 |
| **P1** | `routers/wechat.py` | 680-683 | **`_message_handler_setup` 模块级布尔标志**。`ensure_message_handler()` 用此标志防止重复设置。多 worker 下每个 worker 都认为自己是第一次，都会执行初始化，但实际只有各自进程内生效。 | 功能异常。WeChat 消息处理器设置逻辑混乱。 | 与 WeChatService polling 问题一并解决：WeChat 相关逻辑整体从 API 进程剥离为独立服务 |

---

## P2 — 性能退化或偶发问题

| 优先级 | 文件 | 行号 | 问题 | 影响 | 建议修复方向 |
|:------:|:----|:----:|:----|:----|:----------|
| **P2** | `services/tools/web_tools.py` | 37 | **`WebToolsMixin._search_cache` 类变量进程隔离**。搜索结果缓存 5 分钟 TTL，4 个 worker 各自独立缓存。相同查询可能被不同 worker 重复请求外部 API。 | 性能退化。外部搜索 API 调用量 = worker 数 × 自然调用量。 | ① 搜索缓存迁移到 Redis；② 低优先级，可接受额外 API 调用 |
| **P2** | `services/oauth_service.py` | 22-24 | **`OAuthService._jwks_cache` 类变量进程隔离**。JWKS 公钥缓存 300 秒 TTL。每个 worker 独立从 Platform 拉取 JWKS。 | 性能/偶发。额外 HTTP 请求，量很小可忽略。 | ① 迁移到 Redis；② 低优先级，4 个 worker 每 5 分钟各请求 1 次影响极小 |
| **P2** | `services/rerank_service.py` | 14-15 | **`_shared_rerank_client` 模块级 httpx.AsyncClient + `threading.Lock`**。每个 worker 创建自己的 HTTP 客户端池。`threading.Lock` 在单进程中有效，跨进程不冲突。 | 性能退化。额外连接池资源占用，但每个 worker 独立管理合理。 | ① 当前模式在多 worker 下实际 OK，`threading.Lock` 保护单进程内线程安全；② 无需紧急处理 |
| **P2** | `services/sandbox/base.py` | 986-995 | **`_FUSE_AVAILABLE_CACHE` 模块级缓存**。首次调用 `_check_fuse_cached()` 缓存 FUSE 可用性检查结果。每个 worker 独立检查，结果一致。 | 无实际影响。 | 无需处理，此用法安全 |
| **P2** | `services/cache_manager.py` | 38,122,222,288 | **`MemoryCache`/`DiskCache`/`MetadataCache` 的 `threading.RLock`**。这些缓存是实例级（per-sandbox 或 per-VFS），同一请求内使用。 | 无跨进程问题。 | 无需处理，实例级缓存天然隔离 |
| **P2** | `services/rate_limiter.py` | 35,40 | **`TokenBucket` 的 `threading.RLock` + `asyncio.Lock`**。每 worker 独立限速计数器。4 workers × 读限速 1MB/s = 实际总限速 4MB/s。 | 性能退化。限速不准确，但历史原因（沙箱在子进程中执行，限速器本身只在管理进程中使用）。 | ① 如需精确全局限速，用 Redis 令牌桶；② 当前影响较小 |
| **P2** | `services/file_locker.py` | 26-47 | **`DistributedFileLock` 后台清理线程**。每个 VFS 实例可能创建新的 `DistributedFileLock()`（`services/virtual_filesystem.py:321` 等），每个实例启动一个 daemon 清理线程。 | 性能/资源。同一 worker 内可能多个清理线程，但都是 daemon，资源占用小。 | ① 改为类级共享实例；② 当前影响较小 |
| **P2** | `services/workspace_service.py` | 190 | **`vfs._dir_cache = {}` 内联清缓存**。实例级 VFS 的 dir_cache 清除。 | 无跨进程问题。 | 无需处理 |
| **P2** | `services/llm_service.py` | 1001 | **`llm_service = LLMService()` 模块级单例**。每进程独立创建。 | 无跨进程问题。 | 无需处理 |

---

## P3 — 最佳实践 / 建议

| 优先级 | 文件 | 行号 | 问题 | 影响 | 建议修复方向 |
|:------:|:----|:----:|:----|:----|:----------|
| **P3** | `config.py` | 39 | **无 `WORKERS` 配置项**。缺少显式的 workers 数量配置。 | 运维透明度不足。 | 添加 `WORKERS: int = 1` 配置，在启动脚本中引用 |
| **P3** | `config.py` | 147 | **`FUSE_MOUNT_DIR = "/tmp/feclaw-fuse"` 硬编码**。注释说明"生产改 /mnt/feclaw"，但路径仍在 `/tmp` 下。 | 生产部署时可能被系统清理。 | 生产环境改为 `/mnt/feclaw-fuse`，或在 .env 中覆盖 |
| **P3** | `config.py` | 36 | **`DATABASE_URL_FALLBACK` SQLite 路径相对路径**。`sqlite:///data/feclaw.db` 依赖于进程工作目录，多 worker 启动方式可能改变 cwd。 | 偶发问题。 | 改为绝对路径：`f"sqlite:///{os.path.join(BASE_DIR, 'data/feclaw.db')}"` |
| **P3** | `routers/feclaw_chat.py` | 130-224 | **WebSocket 端点无 session affinity**。`/api/chat/ws` 建立 WebSocket 后需要在同一 worker 维持连接。 | 需负载均衡配置 sticky session。 | 部署时配置 Nginx/Traefik `ip_hash` 或 cookie-based sticky；或 WebSocket 使用 Redis pub/sub 广播 |
| **P3** | `routers/feclaw_chat.py` | 83-105 | **SSE 流式响应无 session affinity**。`/api/chat/stream` 返回 `text/event-stream`。SSE 是长连接，如被代理到不同 worker 会中断。 | 需 sticky session。 | 同 WebSocket：部署层配置 sticky |
| **P3** | `main.py` | 273-278 | **`if __name__ == "__main__"` 使用单 worker**。`uvicorn.run("main:app", ...)` 无 `workers` 参数。 | 当前仅单 worker。 | 改为支持 `--workers N` 的启动方式，或提供 gunicorn 配置 |
| **P3** | `models/database.py` | 17-23 | **MySQL 连接池无 size 配置**。MySQL 模式下的 `create_engine` 使用默认 pool_size=5。4 worker × 5 = 20 连接。 | 连接数合理但缺少显式控制。 | 添加 `pool_size` 和 `max_overflow` 配置 |
| **P3** | `services/sandbox/concurrency.py` | 118 | **Sandbox token DB 路径 `/tmp/feclaw_sandbox_tokens.db`**。跨进程共享的 SQLite 文件放在 `/tmp`，可能被系统清理。 | 偶发问题。 | 移到 `data/` 目录 |
| **P3** | `services/file_locker.py` | 26 | **File lock DB 路径 `/tmp/feclaw_file_locks.db`**。同上。 | 偶发问题。 | 移到 `data/` 目录 |

---

## 详细分析

### 1. SQLite 并发写入（最高优先级）

**现状：**
- `config.py:39`: `USE_MYSQL = False`，默认使用 SQLite
- `config.py:36`: `DATABASE_URL_FALLBACK = "sqlite:///data/feclaw.db"`
- `models/database.py:25-29`: 引擎配置了 `check_same_thread=False`，但无 WAL 模式
- SQLite 默认 journal_mode=DELETE，写操作锁定整个数据库文件

**写操作分布（全项目）：**
- `db.commit()` / `db.add()` / `db.merge()` 广泛分布在 routers/wechat.py、routers/oauth.py、services/chat_service.py、services/feclaw_chat_service.py 等
- 每条消息、每次文件操作都可能触发 `commit()`

**评估：** 即使启用 WAL 模式，SQLite 在高并发写入场景下仍然瓶颈明显。对于 AI 对话平台，建议迁移到 MySQL（代码已预留配置，`USE_MYSQL=True` 即可切换）。

### 2. 内存级全局状态

发现的全部全局状态：

| 位置 | 变量名 | 类型 | 用途 |
|------|--------|------|------|
| `routers/oauth.py:27` | `oauth_states` | `dict` | OAuth 登录 state 临时存储 |
| `routers/wechat.py:687` | `_PENDING_IMAGE_CACHE` | `dict` | 微信图片待处理缓存 |
| `routers/wechat.py:688` | `_PENDING_IMAGE_LOCK` | `threading.Lock` | 图片缓存访问锁 |
| `services/wechat_service.py:1643` | `wechat_service` | `WeChatService` | 进程级单例 |
| `services/wechat_service.py:43-51` | `_instance/_lock` | 类变量 | 单例模式 |
| `services/llm_service.py:1001` | `llm_service` | `LLMService` | 模块级实例 |
| `services/scheduler_service.py:23` | `_scheduler` | `AsyncIOScheduler` | 定时任务调度器 |
| `services/sandbox/concurrency.py:109` | `_global_concurrency_limiter` | `SandboxConcurrencyLimiter` | 并发限制器 |
| `services/tools/web_tools.py:37` | `_search_cache` | 类变量 `dict` | 搜索结果缓存 |
| `services/oauth_service.py:22-24` | `_jwks_cache` | 类变量 | JWKS 公钥缓存 |
| `services/rerank_service.py:14-15` | `_shared_rerank_client` / `_rerank_client_lock` | 模块级 | HTTP 客户端单例 |
| `services/vfs_fuse_daemon.py:1060` | `_SANDBOX_FUSE_REGISTRY` | `dict` | FUSE 实例注册表 |
| `services/sandbox/base.py:986` | `_FUSE_AVAILABLE_CACHE` | `None/bool` | FUSE 可用性缓存 |
| `routers/wechat.py:680` | `_message_handler_setup` | `bool` | 初始化标志 |

### 3. 后台线程/任务

| 位置 | 任务 | 多 Worker 行为 |
|------|------|---------------|
| `services/wechat_service.py` | WeChat SDK polling loop (per-user `asyncio.Task`) | 每个 worker 为同一用户创建独立 polling，重复推送 |
| `services/wechat_service.py` | watchdog task (`asyncio.Task`) | 每个 worker 独立 watchdog，重复重启 |
| `services/scheduler_service.py` | APScheduler (`AsyncIOScheduler`) | 每个 worker 独立调度，重复执行 |
| `services/vfs_fuse_daemon.py:1040` | FUSE 主循环线程 (`threading.Thread`) | 第二个 worker 挂载失败 |
| `services/file_locker.py:46` | 清理过期锁的 daemon 线程 | 每个 DistributedFileLock 实例一个线程 |

### 4. 文件系统假设

| 路径 | 用途 | 多 Worker 风险 |
|------|------|---------------|
| `/tmp/feclaw-fuse` | FUSE 挂载点 | 只能挂载一次，冲突 |
| `/tmp/feclaw_sandbox_tokens.db` | Sandbox token 存储 | 已支持跨进程（WAL 模式），路径需固化 |
| `/tmp/feclaw_file_locks.db` | 分布式文件锁存储 | 已设计为跨进程，路径需固化 |
| `/tmp/wechat_trace/{ts}` | 微信消息追踪日志 | 每 worker 独立写入不同目录，无冲突 |
| `scripts/` 中多个 `/tmp/` 路径 | 数据导入脚本 | 离线脚本，不参与多 worker |

### 5. Session 亲和性要求

需要 sticky session 的端点：

| 端点 | 类型 | 原因 |
|------|------|------|
| `/api/chat/ws` | WebSocket | 长连接，断开后需重连到同一 worker |
| `/api/chat/stream` | SSE (text/event-stream) | 长连接流式响应 |
| `/api/oauth/callback` | HTTP GET | OAuth state 存储在进程内存 |
| 微信消息回调 | HTTP POST | 图片缓存跨请求依赖 |

---

## 扩容路线图（建议）

### 阶段 1：止血（1-2 天，可单 worker 先做）
1. 启用 SQLite WAL 模式（`PRAGMA journal_mode=WAL`）
2. 将 `main.py` 的 DDL 迁移和用户初始化移到独立脚本
3. 将 `/tmp/feclaw_sandbox_tokens.db`、`/tmp/feclaw_file_locks.db` 路径移到 `data/`

### 阶段 2：服务拆分（3-5 天）
4. FUSE 守护进程剥离为独立进程（或容器 sidecar）
5. WeChat polling + watchdog 剥离为独立服务
6. Scheduler 剥离或改用数据库行锁防重

### 阶段 3：状态外置（3-5 天）
7. 部署 Redis
8. OAuth state → Redis
9. WeChat 图片缓存 → Redis
10. 搜索缓存 → Redis（可选）
11. Sandbox 并发限制 → Redis

### 阶段 4：数据库迁移（2-3 天）
12. 部署 MySQL
13. 数据迁移（SQLite → MySQL）
14. 设置 `USE_MYSQL=True`
15. 配置连接池参数

### 阶段 5：上线多 Worker（1 天）
16. 配置 gunicorn + uvicorn workers
17. Nginx/Traefik 配置 sticky session（ip_hash 或 cookie）
18. 灰度验证

---

## 已确认安全的部分

以下模式在多 worker 下是安全的：

- `services/chat_service.py` 的 `asyncio.Lock` — 实例级，随请求生命周期
- `services/cache_manager.py` 的 `threading.RLock` — 实例级
- `services/rate_limiter.py` 的 `TokenBucket` — 实例级，限速不精确但可接受
- `services/file_locker.py` 的 `DistributedFileLock` — 已设计为 SQLite 跨进程共享
- `services/sandbox/concurrency.py` 的 token DB — 已使用 WAL 模式 + SQLite 跨进程共享
- `models/kaoxiang_models.py` — 只读检索库，`check_same_thread=False` 足够
- `services/llm_service.py` 的 `llm_service` 单例 — 每进程独立，无状态共享需求
