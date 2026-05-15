# FeClaw 代码审计报告

**日期：** 2026-05-15
**范围：** Agent 交互内容、本地文件系统 vs VFS、OpenClaw 依赖

---

## 一、Agent 交互内容审查

### HIGH 严重程度

| # | 文件路径 | 行号 | 问题描述 | 严重程度 |
|---|---------|------|---------|---------|
| 1 | `services/message_compactor.py` | 119-121, 256-258, 422-424 | **MessageCompactor 无限递归**：三个公开 API 方法 (`l2_shear`, `l3_micro_compact`, `l4_context_crash`) 调用自身而非私有 `_` 前缀实现，导致 `compact()` 调用时栈溢出。压缩管道完全不可用。 | HIGH |
| 2 | `services/chat_service.py` | 269-272 | **`_load_history` 为空操作**：方法仅含 `pass` 和 `# TODO` 注释，从不加载历史记录。每个聊天会话从零上下文开始，多轮对话记忆功能完全失效。 | HIGH |
| 3 | `services/agent_tools_service.py` | 19 | **`nest_asyncio.apply()` 模块级调用**：无条件在导入时应用，破坏 asyncio 基本保证。在同步工具方法中与临时事件循环配合使用，存在事件循环损坏、资源泄漏风险。 | HIGH |
| 4 | `services/agent_tools_service.py` | 159 | **未定义变量引用**：错误日志中引用 `dir_path`，但参数实际名为 `cos_prefix`。在异常处理中触发 `NameError`，掩盖原始错误，导致 `file_list` 在任何 COS 错误时静默失败。 | HIGH |
| 5 | `services/agent_tools_service.py` | 302, 2651 | **硬编码 COS 键路径**：OCR 和 subagent 图片读取使用硬编码 `f"feclaw/user_workspaces/{self.user_id}{image_path}"`，而非全局配置 `settings.TENCENT_COS_PREFIX`。若 COS 前缀变更，这些工具将静默失败。 | HIGH |
| 6 | `services/agent_tools_service.py` | 1215-1367 | **多个独立事件循环**：4 处同步搜索方法各自创建/销毁事件循环 (`new_event_loop`/`run_until_complete`/`close`)，每次调用都创建新循环，在高并发下可能导致文件描述符泄漏。 | HIGH |

### MEDIUM 严重程度

| # | 文件路径 | 行号 | 问题描述 | 严重程度 |
|---|---------|------|---------|---------|
| 7 | `services/feclaw_chat_service.py` | 128, 150-154, 190-192 | **会话管理与 ChatService 解耦**：`FeClawChatService` 维护 `ConversationSession` 记录，`ChatService` 维护 `ChatContext.history`，两套系统完全独立。会话在 `ConversationSession` 中累积消息，但 LLM 从未收到历史消息（因问题 #2）。 | MEDIUM |
| 8 | `services/feclaw_chat_service.py` | 156 | **ChatService 实例化缺少 agent_hash**：Web 聊天流中不传 `agent_hash`，触发向后兼容路径查询最新 agent，多 agent 用户可能使用错误的 agent。 | MEDIUM |
| 9 | `services/chat_service.py` | 208-257 | **系统提示词重复工具原则**：VFS 文件缺失时回退到硬编码提示词，但 `agent_service.py` 中的 `_build_tools_prompt` 方法从未被调用，属于死代码。 | MEDIUM |
| 10 | `services/agent_tools_service.py` | 1604-1605 | **schedule_reminder 不传 agent_hash**：创建提醒时仅传 `user_id`，导致提醒与 agent 无关，破坏 agent 级隔离模型。 | MEDIUM |
| 11 | `services/agent_tools_service.py` | 2027-2031 | **end_conversation 仅支持微信用户**：无 `messages_json` 参数时需要微信绑定，Web/API 用户无法使用 `end_conversation()` 无参调用。 | MEDIUM |
| 12 | `services/permission_service.py` | 63, 197-198 | **user_id 类型转换不一致**：存储为 `str(agent.user_id)`，但 `chat_service.py` 使用 `int(self.user_id)`，跨服务查询可能不匹配。 | MEDIUM |
| 13 | `services/point_service.py` | 33-42 | **新用户积分竞态条件**：SELECT-then-INSERT 模式非原子操作，并发请求可能导致重复插入。 | MEDIUM |
| 14 | `services/chat_service.py` | 48-49 | **AGENT_PENDING_PROMPT 硬编码 URL 路径**：提示词中含 `POST /api/console/agents/by-hash/{agent_hash}/initialize`，API 路径变更时过时，且暴露内部路由给终端用户。 | MEDIUM |
| 15 | `services/agent_init_service.py` | 348-359 | **agent_hash 碰撞风险**：`secrets.token_hex(2)` 仅 4 字符十六进制（65536 种组合），约 300 agent 时生日悖论使碰撞概率显著。 | MEDIUM |
| 16 | `services/llm_service.py` | 490-522 | **chat_json 浪费 token**：传入 `stream=True` 但收集完整响应后返回，应使用 `stream=False`。 | MEDIUM |
| 17 | `services/llm_service.py` | 280-284 | **智谱 thinking 逻辑仅针对 glm-4.6v**：其他模型始终启用 thinking，忽略 `disable_thinking` 设置。 | MEDIUM |
| 18 | `services/point_service.py` + `services/points_service.py` | 全局 | **双重点数服务实现**：存在 `point_service.py`（类）和 `points_service.py`（模块级函数）两个文件，API 不一致，表明迁移不完整。 | MEDIUM |
| 19 | `services/agent_service.py` | 239 | **_append_to_memory 访问私有 `_vfs` 属性**：`self.tools._vfs.echo(...)` 访问 `AgentToolsService` 私有属性，造成服务间紧耦合。 | MEDIUM |

### LOW 严重程度

| # | 文件路径 | 行号 | 问题描述 | 严重程度 |
|---|---------|------|---------|---------|
| 20 | `services/agent_tools_service.py` | 2029 | **WeChatService() 无异常检查**：直接调用无 try/except，若 `wechat_service` 加载失败将传播 ImportError。 | LOW |
| 21 | `services/feclaw_chat_service.py` | 190-194 | **done 事件先于消息保存**：SSE 流中断时助手消息可能丢失。 | LOW |
| 22 | `routers/console.py` | 747-749 | **Agent 会话列表忽略 agent_hash**：查询仅按 `user_id` 过滤，返回用户的所有 agent 会话。 | LOW |
| 23 | `routers/console.py` | 900, 913 | **SENSITIVE_KEYWORDS 过滤过宽**：子串匹配可能误杀正常字段名。 | LOW |
| 24 | `services/heartbeat_service.py` | 286-293 | **健康检查使用 curl 子进程**：依赖系统安装 curl，应用已导入 httpx，应直接使用。 | LOW |
| 25 | `services/chat_service.py` | 414-439 | **compact_messages 静态方法为死代码**：从未调用，压缩由 `MessageCompactor` 处理。 | LOW |
| 26 | `services/feclaw_chat_service.py` | 313 | **message_count 计数不一致**：重保存已存在 session 时消息总数翻倍。 | LOW |
| 27 | `services/agent_service.py` | 243-264 | **_build_tools_prompt 从未被调用**：工具定义的文本格式为死代码，实际使用函数调用 schema。 | LOW |
| 28 | `services/sandbox_manager.py` | 78 | **vfs.base_path 属性依赖**：若 VFS 对象属性格式变更，沙箱同步将静默失败。 | LOW |

---

## 二、本地文件系统操作 vs VFS

### HIGH 严重程度

| # | 文件路径 | 行号 | 操作 | 问题描述 | 应使用 VFS | 严重程度 |
|---|---------|------|------|---------|-----------|---------|
| 1 | `services/sandbox_manager.py` | 64-105 | `os.makedirs`, `open(local_path, "wb")` | `_sync_vfs_to_local()` 将全部 VFS 文件从 COS 同步到 `/tmp/sandbox/{user_id}/vfs/`，绕过 VFS 安全模型。恶意脚本可访问沙箱内所有物化文件。 | 是 | HIGH |
| 2 | `services/sandbox_manager.py` | 117-151 | `os.walk`, `open(local_path, "rb")` | `_sync_local_to_vfs()` 在子进程执行后将全部本地文件盲上传回 COS，无变更检测、diff 或路径验证。恶意脚本可覆盖任意 VFS 文件（含 `agent/` 目录）。 | 是 | HIGH |
| 3 | `services/sandbox_manager.py` | 173-200, 338-354, 399-403 | `os.path.join`, `os.makedirs`, `open(script_path, "w")` | 沙箱执行将 Python 代码写入临时脚本文件以通过子进程执行。整个执行模型绕过 VFS 中的命令抽象。 | 是（架构层面） | HIGH |

### LOW 严重程度

| # | 文件路径 | 行号 | 操作 | 问题描述 | 应使用 VFS | 严重程度 |
|---|---------|------|------|---------|-----------|---------|
| 4 | `services/agent_tools_service.py` | 2618-2633 | `open("/tmp/spawn_subagent_debug.txt", "a")`, `os.path.getsize`, `os.remove` | 调试日志写入 `/tmp/`。非沙箱数据，但可用 `RotatingFileHandler` 替代。 | 否（调试用） | LOW |
| 5 | `services/virtual_filesystem.py` | 1909-2025 | `tempfile.NamedTemporaryFile`, `open(...)`, `os.unlink` | VFS 内部管道实现（如 `ls | grep foo`）的临时文件。内部实现细节，非 VFS 绕过。 | 否（VFS 内部） | LOW |
| 6 | `services/workspace_service.py` | 382, 385, 433, 460 | `os.path.basename`, `os.path.splitext` | 对 COS 键路径的纯字符串解析，非实际文件系统操作。 | 否（字符串操作） | LOW |
| 7 | `routers/wechat.py` | 727 | `open('/tmp/wechat_image_msg.pkl', 'wb')` | 由 `FECLAW_DEBUG_PICKLE` 环境变量控制的调试 pickle dump，仅调试模式激活。 | 否（调试用） | LOW |
| 8 | `services/wechatbot_sdk/auth.py` | 28, 52-53, 62 | `pathlib.Path.read_text/write_text/unlink/mkdir` | 第三方 WeChat SDK 在 `~/.wechatbot/credentials.json` 管理凭据文件，系统级凭据持久化。 | 否（系统凭据） | LOW |
| 9 | `config.py` | 136-149 | `os.makedirs` | 应用启动时创建 `data/` 和数据库目录。合法的应用基础设施操作。 | 否（应用基础设施） | LOW |
| 10 | `main.py` | 157, 176 | `os.path.join`（StaticFiles 挂载） | FastAPI 静态文件挂载，前端资源服务，非沙箱文件访问。 | 否（Web 服务器） | LOW |
| 11 | `scripts/public_manager.py` | 88-130 | `open()`, `os.path.exists`, `os.makedirs` | 独立管理 CLI 脚本，非服务应用的一部分。所有操作为基于显式本地路径的 CLI 参数。 | 否（独立 CLI） | LOW |

---

## 三、OpenClaw 依赖审查

### 结论：项目可 100% 独立运行，无 OpenClaw 依赖

| # | 文件路径 | 行号 | 引用 | 类型 | 严重程度 |
|---|---------|------|------|------|---------|
| 1 | `code_review_result.md` | 226, 231, 234, 340 | `~/.openclaw/workspace/`, `~/.openclaw/workspace/memory/`, `~/.openclaw/workspace/MEMORY.md` | 文档描述（描述已删除的 `memory_service.py` 旧代码） | LOW |
| 2 | `REQUIREMENTS.md` | 184-186 | 链接到 `/home/lch/.openclaw/workspace/MEMORY.md#...` | 需求文档中的本地开发笔记链接 | LOW |

### 已验证为零 OpenClaw 引用的范围

| 检查类别 | 文件数 | 结果 |
|---------|-------|------|
| Python 源文件 (`**/*.py`) | 80+ | **零引用** - 无 `import openclaw`、无 `from openclaw`、无字符串引用 |
| `requirements.txt` | 1 | **零引用** - 12 个 pip 包均非 OpenClaw |
| `config.py` | 1 | **零引用** - 全部 149 行为标准应用配置 |
| `main.py` | 1 | **零引用** - 全部路由和生命周期无 OpenClaw |
| 环境变量文件 (`.env*`) | 2 | **零引用** - 共 22 行，全为标准密钥/端点 |
| `deploy.sh` | 1 | **零引用** |
| JSON 配置文件 | 2 | **零引用** - `agent_profiles/5178/` 下两个文件无 OpenClaw |
| 文档 (`docs/`) | 2 | **零引用** |
| 脚本 (`scripts/`) | 1 | **零引用** |
| Agent 模板 (`agent_templates/`) | 4 | **零引用** |
| 前端静态资源 (`static/`, `app/public/`) | 全部 | **零引用** |

**关键验证：** 审查报告 (`code_review_result.md`) 声称 `agent_tools_service.py` 中存在的 `memory_save` 工具写入 `~/.openclaw/workspace/memory/`，但在当前源代码中：
- `services/memory_service.py` **不存在**（仅残留 `.pyc` 字节码缓存）
- 所有 `.py` 文件中搜索 `memory_save`、`.openclaw`、`MemoryService` 均 **无结果**
- 该问题已在当前 FeClaw 源代码中消除

---

## 总结

### 按严重程度统计

| 类别 | HIGH | MEDIUM | LOW | 合计 |
|------|------|--------|-----|------|
| Agent 交互 | 6 | 13 | 9 | 28 |
| 文件系统 vs VFS | 3 | 0 | 8 | 11 |
| OpenClaw 依赖 | 0 | 0 | 2 | 2 |
| **合计** | **9** | **13** | **19** | **41** |

### 需优先修复（Top 5）

1. **MessageCompactor 无限递归** — 压缩管道完全不可用
2. **_load_history 空操作** — 多轮对话记忆失效
3. **sandbox_manager 绕过 VFS** — 安全模型完全被绕过
4. **nest_asyncio.apply() 滥用** — 事件循环安全性破坏
5. **file_list 未定义变量** — 错误处理崩溃

---

## 四、安全沙箱代码审查（2026-05-15 增量）

**审查范围：**
- 新增：`routers/sandbox.py`、`services/cache_manager.py`、`services/file_locker.py`、`services/code_analyzer.py`、`services/rate_limiter.py`
- 重写：`services/sandbox_manager.py`（bwrap/seccomp/VFS-bootstrap/token）
- 修改：`services/virtual_filesystem.py`、`services/agent_tools_service.py`、`services/chat_service.py`、`services/feclaw_chat_service.py`、`services/message_compactor.py`、`services/llm_service.py`、`services/point_service.py`、`services/agent_init_service.py`、`services/agent_service.py`、`routers/console.py`、`routers/wechat.py`、`config.py`、`models/agent_profile.py`、`main.py`

### 全量审查结果（2026-05-15 最终）

#### 🔴 语法/编译

| 状态 | 详情 |
|------|------|
| ✅ | 所有 `.py` 文件 `py_compile` 通过 |
| ⚠️ | 3 处 `SyntaxWarning`：无效转义序列 `\.` — `routers/feclaw_domain.py:514,779,1454`（HTML 字符串中的 CSS 类名，运行时无影响）|

#### 🔴 Seccomp BPF 正确性

| 检查项 | 状态 |
|--------|------|
| AUDIT_ARCH_X86_64 = 0xC000003E | ✅ |
| 156 / 4096 条 BPF 指令 | ✅ |
| 跳转偏移计算 | ✅ — `jeq` jt/jf 偏移均正确 |
| 白名单 syscall 覆盖率 | ✅ — 含文件 IO、UDS、内存、线程、时间 |
| 缺失 syscall | ⚠️ LOW — `copy_file_range`(326)、`getgroups`(115)、`sigaltstack`(131) 未在白名单，边缘场景返回 EPERM |

#### 锁与并发安全

| # | 文件 | 行号 | 问题 | 严重程度 | 状态 |
|---|------|------|------|---------|------|
| 17 | `sandbox_manager.py` | 1713-1747 | `_check_file_locks` 写锁不释放 + 无回滚 | HIGH | ✅ **已修复** — finally 释放所有锁 + 部分失败回滚 |
| 18 | `sandbox_manager.py` | 1713-1741 | 部分获取后无回滚 | HIGH | ✅ **已修复** — 失败时回滚所有已获取锁 |
| 23 | `sandbox_manager.py` | 492 | `_active_sandbox_tokens` 无锁保护 | MEDIUM | ✅ **已修复** — 已加 `_sandbox_token_lock` |
| 19 | `virtual_filesystem.py` | 300,1398,1445,1515,1622,1696 | **VFS 操作每次新建 `DistributedFileLock`** — `read_file`/`touch`/`mkdir`/`rm`/`cp`/`mv` 各创建新 SQLite 连接 + daemon 线程。高并发线程泄漏。 | MEDIUM | ❌ 待修复 |
| N1 | `rate_limiter.py` | 43-78 | **TokenBucket 同步/异步共享 `self.tokens` 但使用不同锁** — `consume()` 用 `_lock`(RLock)，`async_consume()` 用 `_async_lock`(asyncio.Lock)，互不互斥。高并发下 sync+async 消费者可能超额消费。 | MEDIUM | ❌ 新发现 |
| N2 | `sandbox_manager.py` | 1603-1661 | **`start_background` 泄漏 slot/token** — `acquire` 后若文件写入或 `Popen` 抛异常，concurrency slot 和 token 永不释放。 | MEDIUM | ❌ 新发现 |
| N3 | `sandbox_manager.py` | 1791-1797 | **`_vfs_file_handler` 写入绕过文件锁** — sandbox 执行期间通过 UDS 写入 COS 时不检查 `DistributedFileLock`，两个并发 sandbox 可同时写同一文件。 | MEDIUM | ❌ 新发现 |
| 21 | `sandbox_manager.py` | 1228,1260 | `sandbox_token` 在 try 内定义、finally 中使用 — 若异常发生在定义前则 `UnboundLocalError`。 | LOW | ❌ 待修复 |
| 22 | `sandbox.py` | 66 | `_sandbox_managers` 无锁保护 + 无淘汰 — 多线程并发访问 dict 无锁；实例永不清理导致内存增长。 | LOW | ❌ 待修复 |

#### 资源泄漏

| # | 文件 | 问题 | 状态 |
|---|------|------|------|
| 29 | `main.py:141-148` | Unix socket 子进程崩溃无自动重启 | ⚠️ LOW — daemon 进程依赖父进程 |
| 22 | `sandbox.py:66` | `_sandbox_managers` 无限增长 | ⚠️ LOW — 需 LRU 淘汰 |
| 19 | `virtual_filesystem.py` | 每次 VFS 操作泄漏 daemon 线程 | ⚠️ MEDIUM — 见上 |
| — | `main.py:50-51` | 启动时清理旧 socket ✅ | ✅ 正确 |

#### VFS Bootstrap 完整性

| 检查项 | 状态 |
|--------|------|
| `open()` 所有模式 (r/w/a/rb/wb/r+/w+) | ✅ — `_vfs_open` + `_VFSFileIO` 覆盖 |
| `os.*` hooks (listdir/scandir/stat/mkdir/makedirs/unlink/remove/rmdir/walk/rename) | ✅ |
| `os.path.*` hooks (exists/isfile/isdir/getsize) | ✅ |
| `pathlib.Path` hooks (read_text/write_text/read_bytes/write_bytes/exists/is_file/is_dir/iterdir/glob/stat/unlink/mkdir) | ✅ |
| `shutil` hooks (copy/copy2/move/rmtree) | ✅ |
| Unix socket transport (`httpx.HTTPTransport(uds=...)`) | ✅ |
| N4 — 文本模式返回 bytes | ⚠️ LOW — `_vfs_open` 替换 `builtins.open`，但 `_VFSFileIO.read()` 始终返回 bytes；文本模式 'r' 下应返回 str。`io.TextIOWrapper` 包装缺失 |
| #26 — `_vfs_path_to_api` 死代码 (sandbox_manager.py:620-621) | ⚠️ LOW |

#### 审计修复回归验证

| 原始 # | 问题 | 状态 |
|--------|------|------|
| 1 | MessageCompactor 无限递归 | ✅ 保持修复 |
| 2 | _load_history 空操作 | ✅ 保持修复 |
| 4 | 未定义变量 dir_path | ✅ 保持修复 |
| 5 | 硬编码 COS key 前缀 | ✅ 保持修复 |
| 8 | ChatService 缺少 agent_hash | ✅ 保持修复 |
| 10 | schedule_reminder 缺少 agent_hash | ✅ 保持修复 |
| 11 | end_conversation 仅微信 | ✅ 保持修复 |
| 3 | nest_asyncio.apply() 全局 | ✅ 保持修复 |
| — | check_and_use_points → PointService.try_deduct | ✅ 完全迁移，`points_service.py` 已删除 |
| — | self.tools._vfs 私有访问 | ✅ 保持修复 |
| #17 | _check_file_locks 锁不释放 | ✅ **今日新修** |
| #18 | _check_file_locks 无回滚 | ✅ **今日新修** |
| #20 | _vfs_mkdir_handler 忽略 parents | ✅ **今日新修** |
| #23 | _active_sandbox_tokens 无锁 | ✅ **今日新修** |

**确认：19 项审计问题中 14 项已修复，5 项待修复（#19, #21, #22, #25-#30）。0 项回退。**

#### 兼容性

| 检查项 | 状态 |
|--------|------|
| API 路由路径变更 | ✅ 无变更（sandbox 路由为新增） |
| API 签名不兼容变更 | ✅ 无 |
| 模型字段新增 | ⚠️ LOW — `AgentProfile.parallel_sandbox`, `lock_behavior` 为新增列，SQLite 需 `ALTER TABLE`（现有迁移逻辑按需添加列）；MySQL 需手动迁移 |
| Config 新增设置 | ⚠️ LOW — 5 个 `SANDBOX_*` 设置均有默认值，向后兼容 |
| 方法重命名 | ✅ `PointsService` → `PointService`，旧引用已全部更新 |

---

### 统计汇总

| 审查领域 | ✅ 通过 | HIGH | MEDIUM | LOW | 状态 |
|---------|--------|------|--------|-----|------|
| 语法编译 | 全部通过 | 0 | 0 | 3 | 🟢 |
| Seccomp BPF | 全部正确 | 0 | 0 | 1 | 🟢 |
| 锁/并发 | 4 项已修 | 0 | 3 | 2 | 🟡 |
| 资源泄漏 | — | 0 | 1 | 2 | 🟡 |
| VFS Bootstrap | 全部覆盖 | 0 | 0 | 2 | 🟢 |
| 审计回归 | 14/14 保持 | 0 | 0 | 0 | 🟢 |
| 兼容性 | 无 breaking | 0 | 0 | 2 | 🟢 |
| **合计** | — | **0** | **4** | **12** | 🟡 |

### 待修复（按优先级）

| 优先级 | # | 问题 | 文件 |
|--------|---|------|------|
| 1 | N2 | `start_background` 泄漏 slot/token | `sandbox_manager.py:1603-1661` |
| 2 | #19 | VFS 操作每次创建 `DistributedFileLock` | `virtual_filesystem.py` (6处) |
| 3 | N3 | `_vfs_file_handler` 写入绕过文件锁 | `sandbox_manager.py:1791-1797` |
| 4 | N1 | TokenBucket sync/async 不同锁共享状态 | `rate_limiter.py:43-78` |
| 5 | #21 | `sandbox_token` 脆弱作用域 | `sandbox_manager.py:1228` |
| 6 | #22 | `_sandbox_managers` 无锁+无淘汰 | `sandbox.py:66` |
| 7 | N4 | VFS text mode 返回 bytes 非 str | `sandbox_manager.py:652-656` |
| 8-12 | #25-#29 | 各 LOW 问题 | 多处 |
