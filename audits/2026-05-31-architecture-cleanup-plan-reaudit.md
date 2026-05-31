# 架构清理计划 v1（更新版）— 再审报告

审计日期：2026-05-31

## 范围

对 `FeClaw/docs/architecture_cleanup_plan.md` v1 更新版（新增 §14-20）的第二次批判性审查。重点验证新增章节的代码准确性，以及原始章节中未被修正的残余问题。

---

## 新增章节验证（§14-20）

### 已验证正确的部分

| 章节 | 声称 | 验证结果 |
|------|------|---------|
| §14 | `message_compactor.py:669` 需要改为 AgentExecutor | ✅ `pre_compact_memory_save` 的 `agent` 参数通过 duck-typing 调用 `chat_with_tools`，改为 AgentExecutor 兼容 |
| §14 | AgentExecutor 构造签名 `(agent_hash, tools, blocked_tools)` | ✅ `agent_executor.py:42` 确认 |
| §15 | `_load_history()` 必须加 channel 过滤 | ✅ `chat_service.py:457-459` 确认无 channel 过滤 |
| §16 | SQLite `->>` 不兼容，改用 `func.json_extract()` | ✅ 正确方案 |
| §18 | ChatInput 两阶段过渡策略 | ✅ 兼容方案合理 |
| §20 | 附件 SHA256 哈希去重 | ✅ 方案结构合理 |

---

## CRITICAL

### 1. §17 ScheduledTask 迁移 SQL 有类型不匹配

**位置**: 方案 §17 第 610-617 行

```sql
UPDATE scheduled_tasks SET agent_hash = (
    SELECT agent_hash FROM wechat_bindings
    WHERE user_id = scheduled_tasks.user_id LIMIT 1
) WHERE agent_hash = '' OR agent_hash IS NULL;
```

**实际类型**：
- `scheduled_tasks.user_id` = `Column(String(32))` — `models/database.py:209`
- `wechat_bindings.user_id` = `Column(Integer, ForeignKey("users.id"))` — `models/database.py:76`

`VARCHAR(32)` 和 `INTEGER` 的比较在 SQLite 中**不会匹配**（SQLite 是严格类型比较的，除非启用亲和类型转换）。`"123" != 123` 在 SQLite 的 `WHERE` 中。

**后果**：迁移 SQL 静默执行成功但更新 0 行，所有旧定时任务的 `agent_hash` 保持空字符串。

**建议**：修正为显式类型转换：
```sql
UPDATE scheduled_tasks SET agent_hash = (
    SELECT wb.agent_hash FROM wechat_bindings wb
    WHERE CAST(wb.user_id AS TEXT) = scheduled_tasks.user_id LIMIT 1
) WHERE agent_hash = '' OR agent_hash IS NULL;
```
或使用 Python 迁移脚本逐行处理。

### 2. §12 ChatHistory DDL 对已存在的 channel 列会报错

**位置**: 方案 §12 第 436 行

```sql
ALTER TABLE chat_history ADD COLUMN channel VARCHAR(16);
```

**实际情况**：`ChatHistory.channel` 列已在模型中定义（`models/database.py:354`），且 `__table_args__` 中没有 `extend_existing=True`。这意味着 SQLAlchemy 在 `Base.metadata.create_all()` 时可能已创建此列。

如果列已存在，`ALTER TABLE ADD COLUMN` 会报错 `duplicate column name: channel`。SQLite 3.31 不支持 `ADD COLUMN IF NOT EXISTS`。

**建议**：迁移脚本中检查列是否存在：
```sql
-- 安全方式：用 Python try/except 包裹，或先 PRAGMA table_info
```
```python
# 推荐：用 SQLAlchemy 检查
from sqlalchemy import inspect
inspector = inspect(engine)
columns = [c['name'] for c in inspector.get_columns('chat_history')]
if 'channel' not in columns:
    conn.execute(text("ALTER TABLE chat_history ADD COLUMN channel VARCHAR(16)"))
```

### 3. §14 message_compactor.py 的 AgentService 替换需要 tools 实例

**位置**: 方案 §14 第 553-557 行

```python
# 新
from services.agent_executor import AgentExecutor
executor = AgentExecutor(agent_hash, tools, blocked_tools=[...])
async for step in executor.chat_with_tools(messages):
```

`AgentExecutor.__init__` 需要 `tools: AgentToolsService`（`agent_executor.py:42`）。但在 `pre_compact_memory_save` 被调用的上下文中，不一定有现成的 `AgentToolsService` 实例。

查看调用链：
1. `MessageCompactor.compact(messages, agent, workspace_root)` — `agent` 由调用方传入
2. `MessageCompactor.pre_compact_memory_save(messages, agent, workspace_root)` — 同上
3. `MessageCompactor.pre_compact_save(messages, agent, workspace_root)` — 快捷方法

`agent` 参数当前的 duck-typing 只要求有 `chat_with_tools` 或 `chat` 方法。如果替换为 `AgentExecutor`，调用方需要先构造 `AgentToolsService(agent_hash)`。

**当前所有调用方都不传 agent 参数**（`chat_service.py:578-580` 的 L2-L4 剪切不传 agent）。如果未来有人想启用 `pre_compact_memory_save`，他们需要传入 AgentExecutor。

**建议**：在 §14 中补充 tools 构造说明：
```python
from services.agent_tools_service import AgentToolsService
tools = AgentToolsService(agent_hash)
executor = AgentExecutor(agent_hash, tools, blocked_tools=[...])
```

---

## HIGH

### 4. §13 SchedulerService 漏掉了 `generate_reminder_content_async`

**位置**: `services/scheduler_service.py:775-808`

```python
async def generate_reminder_content_async(user_id: str, task_content: str) -> str:
    agent = AgentService(user_id)  # line 789
    async for chunk in agent.chat(messages, stream=False):
```

方案 §13 修复了 `execute_task_tool_flow`（line 337）但**完全遗漏了 `generate_reminder_content_async`**（line 789），该函数也使用 `AgentService(user_id)`。

**影响**：删除 AgentService 后此函数崩溃，定时提醒的预生成功能失效。

**建议**：在 §13 或 §14 中增加此函数的迁移方案。该函数用 `agent.chat()` 做纯 LLM 调用（无工具），可以改用 `llm_service.chat()` 或通过 ChatService。

### 5. §15 `_load_history()` 签名变更未明确参数

**位置**: 方案 §15 第 568-577 行

```python
def _load_history(self, session_id, since=None):
    query = db.query(ChatHistory).filter(
        ChatHistory.user_id == int(self.user_id),
        ChatHistory.agent_hash == self.agent_hash,
        ChatHistory.channel == self.channel,
        ChatHistory.session_id == session_id
    )
```

**当前代码**（`chat_service.py:453`）：
```python
async def _load_history(self):  # 无参数
    records = db.query(ChatHistory).filter(
        ChatHistory.user_id == int(self.user_id),
        ChatHistory.agent_hash == self.agent_hash
    )...
```

新增 `session_id` 参数意味着所有调用方（ChatService.chat()、FeClawChatService）都需要修改调用签名。方案没有提到这个传递路径。

**建议**：明确 `session_id` 从哪里传入——是从 `ChatService.__init__` 还是从 `chat()` 调用方。推荐从 `__init__` 传入，与 `channel` 同级。

### 6. §5 _load_history 缺少 WeChat session_reset_at 过滤

**位置**: 方案 §5 第 129-140 行

方案 §5 的 `_load_history()` 改为从 ChatHistory 加载，但没有处理 WeChat 的 `session_reset_at` 过滤逻辑。

**现状**: WeChat 通过 `WeChatBinding.session_reset_at` 标记新会话起点（`session_tools.py:202`），在 `wechat.py:1444` 处查 WeChatMessage 时用 `WHERE created_at > session_reset_at` 过滤。

**迁移到 ChatHistory 后**: `_load_history()` 需要知道 `session_reset_at` 来过滤。这需要：
1. ChatService 能访问 `WeChatBinding.session_reset_at`
2. 或者 `session_reset_at` 复制到 ChatHistory 查询上下文

方案 §15 加入了 `session_id` 和 `since` 参数，但没有说明 `since` 就是 `session_reset_at`，以及它从哪里来。

**建议**: 明确 `since` 参数的语义——就是 `session_reset_at`。ChatService 初始化时需传入或查询此值。

### 7. §11 删除 `_auto_save_current_session` 残留孤儿数据

**位置**: 方案 §11 第 409-410 行

`_auto_save_current_session()` 创建的 ConversationSession 记录**不设置 `agent_hash`**（`routers/wechat.py:561-566`），因为 `ConversationSession.agent_hash` 是 `nullable=False` 的 `String(4)` 列（`database.py:189`）。

**实际代码**:
```python
session = ConversationSession(
    session_id=autosave_id,
    user_id=user_id,
    messages=messages_json,
    summary=f"[自动保存] 用户于 {datetime.now().strftime('%Y-%m-%d %H:%M')} 的对话"
)
# 没有 agent_hash!
```

如果 `agent_hash` 在 DB 中是 `NOT NULL`，这个 INSERT 会在 SQLite 上成功（SQLite 不强制 NOT NULL 约束的默认值），但值为 NULL。

方案 §11 说要删除这个函数，但没有提到清理已有的 autosave 孤儿记录。

**建议**: 删除前先清理：
```sql
DELETE FROM conversation_sessions WHERE session_id LIKE 'autosave-%';
```

---

## MEDIUM

### 8. §19 文本去重存在误判风险

**位置**: 方案 §19 第 686-692 行

```python
# ② 文本去重（前 3 条 msg 的比较）
recent = db.query(ChatHistory).filter(
    ChatHistory.session_id == "wechat_main",
    ChatHistory.role == "user"
).order_by(ChatHistory.created_at.desc()).limit(3).all()

if any(r.content == user_input for r in recent):
    return ""  # 历史去重
```

**问题**：
- 前 3 条检查窗口太宽：用户发送 "继续" → Agent 回复 → 用户再发 "继续" → 间隔仅 2 条消息，会被误判为重复
- 只检查最近 3 条有个边界情况：攻击者发送 A, B, C, A — 第 4 条 A 不会匹配最近 3 条 (B, C, A 中的 A 是刚才发的那条的前一条...实际是 A, B, C 三条中不包含 A，所以第 4 条不会匹配。但换一种：A, B, C, A — 最近 3 条用户消息是 A, C, B...不对，这是按 created_at desc 的，所以最近 3 条 user role 是 C, B, A，不包含新的 A)

实际上极端情况很少见，但核心问题是：**文本去重解决的是 WeChat msg_id 机制失效的场景**，而 msg_id 失效本身是假设性的。文本去重引入的 false positive（如用户多次发 "继续"）比 msg_id 失效更常见。

**建议**: 将文本去重作为可选增强，默认关闭；或将窗口缩小到 1 条（仅检查紧邻的上一条 user 消息）。

### 9. §5 WeChat MAX_HISTORY_MESSAGES 与现有 10 条限制不一致

**位置**: 方案 §5 第 136 行

```python
).order_by(ChatHistory.created_at.asc()).limit(MAX_HISTORY_MESSAGES * 2).all()
```

`MAX_HISTORY_MESSAGES = 20` → 加载 40 条。但 WeChat 路径当前限制约 10 条消息（原始审计 #9）。方案 §7 提到"保留 buffer/限流/typing 等 WeChat 特有逻辑在 renderer 层"，但没有说明如何将 10 条限制传递给 `_load_history()`。

**建议**: 与第一版审计 #9 建议一致 — `_load_history()` 应支持可配置 `max_messages`。

### 10. §12 VFS 查看接口缺少路径遍历防护

**位置**: 方案 §12 第 456-460 行

```python
@router.get("/api/v0.2/vfs/view")
async def view_vfs_file(path: str, user_id: int = Depends(get_current_user)):
    return FileResponse(fs_path, media_type=mime_type)
```

`path` 参数通过 query string 传入，没有提到路径校验。攻击者可通过 `path=../../etc/passwd` 读取任意文件。

**建议**: 添加路径边界检查——限制在 Agent 的 VFS 根目录内。

### 11. §20 附件哈希去重缺少引用计数

**位置**: 方案 §20

```python
existing_key = f"agents/{agent_hash}{dedup_path}"
if tools.storage.file_exists(existing_key):
    return f"vfs://{dedup_path}"
```

去重只检查文件是否存在，不维护引用计数。如果：
1. 文件被 Agent 通过 VFS 工具删除（`rm /uploads/dedup/ab/abcdef.jpg`）
2. 另一条消息的 attachment 仍引用 `vfs:///uploads/dedup/ab/abcdef.jpg`
3. 引用断裂 → 前端展示 404

**建议**: 哈希去重路径应设为只读（Agent 工具不可删除），或用引用计数保护。

### 12. §12 `session_id` 列加在 ChatHistory 后 Web 路径的冲突

**位置**: 方案 §12 + §15

方案在 ChatHistory 加 `session_id` 列用于查询。但 Web 当前使用 `ConversationSession` 管理会话——`FeClawChatService` 的 `session_id` 来自 `ConversationSession.session_id`，不来自 ChatHistory。

添加 `ChatHistory.session_id` 后，两个表持有冗余的会话标识：
- `ConversationSession.session_id` — JSON blob 的主键
- `ChatHistory.session_id` — 行级存储的过滤字段

如果 Web 迁移到 ChatHistory（方案 §8），ConversationSession 的 `messages` JSON 就冗余了。但方案 §6 明确说 "Web 不变，ConversationSession 继续使用"。这意味着：
- ChatHistory 行有 `session_id`（写入时填充）
- Web 依然从 ConversationSession.messages JSON 加载历史
- ChatHistory 的 `session_id` 对 Web 没有实际用途

这是一个半迁移状态，造成两套数据维护但 Web 只用其中一套。

**建议**: 在方案中明确 Web 何时/是否迁移到 ChatHistory。如果暂时不迁移，`session_id` 仅在 WeChat 渠道（`session_id='wechat_main'`）有意义。

---

## LOW

### 13. §19 文本去重的 session_id 硬编码

文本去重查询硬编码 `session_id == "wechat_main"`，但第 §10 节定义了 session_id 格式为 `{channel}_{identifier}`。如果未来 WeChat 使用非 `wechat_main` 的 session_id，去重逻辑需要修改。

### 14. §13 修复后 `task.channel` 可能为 NULL

方案 §13 第 516 行：
```python
channel=task.channel or "wechat",
```

`task.channel` 在模型中是 `nullable=True`（`database.py:228`）。老旧数据 channel 为 NULL，fallback 到 "wechat" 是合理的。但如果未来有 Web 定时任务，fallback 会错误地路由到 WeChat。

**建议**: 迁移 SQL 应填充所有 NULL channel 值（§17 已有 `UPDATE SET channel = 'wechat' WHERE channel IS NULL`，确认这涵盖了此场景）。

---

## 汇总

| # | 问题 | 章节 | 严重性 |
|---|------|------|--------|
| 1 | ScheduledTask 迁移 SQL 类型不匹配（String vs Integer） | §17 | **CRITICAL** |
| 2 | ChatHistory.channel DDL 可能在列已存在时报错 | §12 | **CRITICAL** |
| 3 | message_compactor 的 AgentExecutor 替换需要 tools 构造说明 | §14 | **CRITICAL** |
| 4 | `generate_reminder_content_async` 的 AgentService 引用被遗漏 | §13 | HIGH |
| 5 | `_load_history()` 签名变更的参数传递路径未明确 | §15 | HIGH |
| 6 | WeChat session_reset_at 过滤在 ChatHistory 方案中缺失 | §5 | HIGH |
| 7 | 删除 `_auto_save_current_session` 残留孤儿 ConversationSession | §11 | HIGH |
| 8 | 文本去重 false positive 风险（"继续"等短命令） | §19 | MEDIUM |
| 9 | WeChat 10 条限制在统一 `_load_history()` 后丢失 | §5 | MEDIUM |
| 10 | VFS 查看接口缺少路径遍历防护 | §12 | MEDIUM |
| 11 | 附件哈希去重缺少引用计数保护 | §20 | MEDIUM |
| 12 | ChatHistory.session_id 对 Web 路径暂时无实际用途 | §12 | MEDIUM |
| 13 | 文本去重 hardcode session_id | §19 | LOW |
| 14 | task.channel NULL fallback 无 channel 上下文 | §13 | LOW |

## 与第一版审计的交叉验证

第一版审计中未被新方案修正的残余问题：

| 原 # | 问题 | 状态 |
|------|------|------|
| 原 #4 | end_conversation 过渡期时序竞争 | 方案 §5、§15 未覆盖此细节 |
| 原 #7 | dual-write 无事务保证 | 方案未涉及 |
| 原 #8 | ConversationSession 退休策略不明确 | 方案 §6 选择保持现状，造成冗余 |
| 原 #10 | pre_hook 在 WeChat 管道中的注入时机 | 方案 §4 未明确执行顺序 |
| 原 #11 | end_conversation 迁移后 WeChatMessage 语义 | 方案 §5 涉及但未完全覆盖 |
| 原 #13 | _auto_save 删除后的孤儿数据 | **新方案 §11 仍未处理** |

## 关键建议

1. **修复 §17 迁移 SQL 的类型不匹配** — 这是 100% 不会匹配的 WHERE 条件
2. **§12 DDL 迁移加 existence check** — 避免重复执行报错
3. **补充 `generate_reminder_content_async` 的迁移方案** — §13 遗漏了第二处 AgentService(user_id) 引用
4. **明确 `_load_history()` 的 `session_id` 和 `since` 参数来源** — 从 ChatService.__init__ 还是 chat() 传入
5. **重新评估 §19 的文本去重** — false positive 风险可能超过收益
