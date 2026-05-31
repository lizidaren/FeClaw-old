# 架构清理计划 v1（更新版 §21）— 三审报告

审计日期：2026-05-31

## 范围

对 `architecture_cleanup_plan.md` v1 新增 §21（再审修正）的批判性验证。重点确认修正是否正确，以及是否引入了新的问题。

---

## CRITICAL

### 1. §21.3 使用 SUBAGENT_BLOCKED_TOOLS 会阻断 pre_compact 的文件写入

**位置**: 方案 §21.3 第 777 行

```python
executor = AgentExecutor(agent_hash, tools, blocked_tools=SUBAGENT_BLOCKED_TOOLS)
```

**`SUBAGENT_BLOCKED_TOOLS` 的实际内容**（`agent_executor.py:25-36`）：
```python
SUBAGENT_BLOCKED_TOOLS = [
    "spawn_subagent",
    "end_conversation",
    "create_cron_job",
    "schedule_reminder",
    "file_write",       # ← 被禁止！
    "file_delete",      # ← 被禁止！
    "file_append",      # ← 被禁止！
    "edit",             # ← 被禁止！
    "bash",             # ← 被禁止！
    "python_background",
]
```

**但 `pre_compact_memory_save` 的核心指令是**（`message_compactor.py:640-648`）：
```
请立即使用 `file_write` 工具保存以下内容到 workspace/：
1. 当前任务的进展和状态
2. 已完成的重要决策
...
使用方式：
file_write(path="workspace/context_backup.md", content="要保存的内容")
```

Agent 收到指令要调用 `file_write`，但 `file_write` 在 blocked_tools 中。LLM 会尝试调用 → 工具被拦截 → 返回错误 → pre_compact 失败。压缩功能的核心保护机制被破坏。

**根因**：`SUBAGENT_BLOCKED_TOOLS` 是为 sandboxed subagent 设计的（禁止文件操作），但 pre_compact 不是 subagent 场景——它需要 Agent 主动写文件保存上下文。

**建议**：使用裁剪后的列表：
```python
# pre_compact 场景：允许文件操作，仅阻止创建新 Agent/任务
PRE_COMPACT_BLOCKED_TOOLS = [
    "spawn_subagent",
    "end_conversation",
    "create_cron_job",
    "schedule_reminder",
]
executor = AgentExecutor(agent_hash, tools, blocked_tools=PRE_COMPACT_BLOCKED_TOOLS)
```

### 2. §4 微信去重钩子的示例代码仍使用 `.astext`

**位置**: 方案 §4 第 107 行

```python
ChatHistory.meta["wechat_metadata"]["msg_id"].astext == msg_id
```

尽管 §16 已说明 `.astext` 需要 SQLite 3.38+（本环境 3.31 不支持），且 §21.8 给出了 `func.json_extract()` 的正确写法，但 **§4 是"微信去重钩子"的 canonical 示例**——开发者自然会先看到 §4 并直接复制。

方案中有三个地方涉及去重查询：
- §4 line 107 — **仍错误**（`.astext`）
- §16 line 592 — **已修正**（`func.json_extract()`）
- §21.8 line 883 — **已修正**（`func.json_extract()`）

§4 的示例代码作为入口节，应该同步修正。

**建议**: 将 §4 line 107 改为：
```python
func.json_extract(ChatHistory.meta, '$.wechat_metadata.msg_id') == msg_id
```
并添加 `from sqlalchemy import func` 导入。

---

## HIGH

### 3. §21.4 `generate_reminder_content_async` 签名变更破坏两处调用方

**位置**: 方案 §21.4 第 796 行

```python
# 新签名
async def generate_reminder_content(task: ScheduledTask):
```

**当前代码中的两处调用方**：

| 位置 | 当前调用 | 能否传递 ScheduledTask |
|------|---------|----------------------|
| `scheduler_service.py:152-153` | `generate_reminder_content_async(task.user_id, task.content)` | ✅ 有 `task` 对象 |
| `scheduler_service.py:841` | `generate_reminder_content_async(user_id, content)` | ❌ 只有 `user_id` 和 `content`（从 dict 解出） |

第二处（line 841）的上下文是：
```python
for task in tasks:               # tasks 是 dict 列表
    user_id = task["user_id"]    # 从 dict 取值
    content = task["content"]
    generated_content = await generate_reminder_content_async(user_id, content)
```

`tasks` 来自 API 查询结果转 dict，不包含 `agent_hash`。新签名 `generate_reminder_content(task: ScheduledTask)` 需要访问 `task.agent_hash`，但 dict 中没有这个字段。

**建议**：要么
- 从 dict 中同时取出 `agent_hash` 传递给新函数
- 或在函数内部保留 `user_id` → `agent_hash` 的 fallback 逻辑

### 4. ChatService.__init__ 签名变更在计划中碎片化

**位置**: §3、§15、§21.5 各给出不同版本的 `__init__` 签名

| 章节 | 签名 |
|------|------|
| §3 line 66 | `__init__(self, agent_hash, channel, pre_process_hook=None)` |
| §21.5 line 816-817 | `__init__(self, agent_hash, channel, session_id=None, since=None, pre_process_hook=None)` |

§21.5 扩展了 `__init__` 加了 `session_id` 和 `since`。但：

- 没有说明 `since` 参数名是否合适（Python 没有 `since` 关键字，但容易和 SQL/API 中的 "since" 语义混淆）
- 没有展示 `self.session_id` 和 `self.since` 在 `_save_conversation()` 中如何填充到 ChatHistory 行
- 没有说明 `session_id` 和 `channel` 的关系——如果 `session_id = "wechat_main"`，`channel = "wechat"`，两者信息重复但 plan 声称 "session_id 仅调试便利，不做路由"

**建议**：在方案中选一个统一的 `__init__` 签名并集中展示，明确每个参数的语义和默认值。

---

## MEDIUM

### 5. `create_reminder()` 本身已写 `channel`——计划指引不准确

**位置**: 方案 §17 第 619 行

> "并更新 `create_reminder()` 函数确保新任务也写入 `agent_hash` 和 `channel`。"

**实际代码**（`scheduler_service.py:458-473`）：
```python
task = ScheduledTask(
    ...
    agent_hash=agent_hash or "",  # line 460 — 已经写入
    channel=channel,              # line 472 — 已经写入
)
```

`create_reminder()` **已经支持** `agent_hash` 和 `channel` 参数并写入 DB。真正需要修复的是 **调用方**——`schedule_reminder`、`create_cron_job` 这些工具函数在调用 `create_reminder()` 时可能不传 `agent_hash`/`channel`。

**建议**：修正计划中的描述，明确需要检查的是工具层的调用方而非 `create_reminder` 定义。

### 6. §21.8 AND 去重逻辑使文本去重几乎成为 no-op

**位置**: 方案 §21.8 第 879-896 行

```python
msg_id_match = existing is not None
text_match = recent and recent.content == user_input

if msg_id_match and text_match:
    return ""  # 重复
```

AND 逻辑意味着：**msg_id 相同 AND 文本相同** → 视为重复。

但 WeChat 的 `msg_id` 是全球唯一的。同一个 msg_id 的文本必然相同（它对应同一条 WeChat 消息）。所以 AND 逻辑等价于纯 msg_id 去重——文本检查永远是冗余的验证。

唯一不同的场景是 "msg_id 被 WeChat 服务端异常重用时文本不同"——但代码只是打了个 warning，不去重。这是正确的行为，但意味着这一节不再提供任何 "增强" 价值。

**建议**：可以考虑去掉文本去重部分，简化 pre_hook；或保留文本去重但改回 OR 逻辑（msg_id 重复 OR 文本重复），同时将文本窗口缩小为 1 条并加时间窗限制（如 5 秒内）。

### 7. `meta` 键访问模式不一致

**位置**: 方案中多处

| 章节 | 访问方式 |
|------|---------|
| §4 line 107 | `ChatHistory.meta["wechat_metadata"]["msg_id"]` — SQLAlchemy JSON 索引 |
| §21.8 line 872 | `meta.get("wechat_metadata", {})` — Python dict 安全访问 |
| §21.8 line 672 | `wetchat_meta` — 拼写错误（`wetchat` 而非 `wechat`） |

**建议**：统一 `meta` 访问模式和拼写。

---

## LOW

### 8. §15 `_load_history(session_id, since=None)` 与 §21.5 `self.since` 命名冲突

§15 line 568 的参数名是 `since`（局部参数），§21.5 line 819 的实例属性也是 `self.since`。如果在 `_load_history` 里同时存在实例属性和局部参数同名，会产生混淆：
```python
def _load_history(self):
    query = ...filter(ChatHistory.created_at > self.since)  # 用实例属性
```
vs
```python
def _load_history(self, session_id, since=None):  # 局部参数遮蔽实例属性
```

**建议**：统一为实例属性 `self.session_reset_at` 或 `self.since`，去掉函数参数。

### 9. §13 `execute_scheduled_task` 替换遗漏了调用方 `_execute_scheduled_task`

`scheduler_service.py:114` 通过 APScheduler 调度 `_execute_scheduled_task`：
```python
_scheduler.add_job(_execute_scheduled_task, trigger, ...)
```

方案 §13 重命名 `execute_task_tool_flow` → `execute_scheduled_task`，但没有追踪这个调度入口是否需要修改。

**建议**：在全文中搜索 `execute_task_tool_flow` 和 `_execute_scheduled_task` 的引用关系。

### 10. §21.2 DDL migration 使用 `inspect(engine)` 但 engine 来源未说明

```python
inspector = inspect(engine)  # engine 从哪来？
```

FeClaw 使用 `get_session()` 上下文管理器获取会话，不是直接使用 engine。迁移脚本中需要从 `SessionLocal` 获取 engine：
```python
from models.database import SessionLocal
engine = SessionLocal().get_bind()
```

---

## 汇总

| # | 问题 | 章节 | 严重性 | 状态 |
|---|------|------|--------|------|
| 1 | SUBAGENT_BLOCKED_TOOLS 阻止 pre_compact 必用的 file_write | §21.3 | **CRITICAL** | 新发现 |
| 2 | §4 去重示例仍使用不兼容的 `.astext` | §4 | **CRITICAL** | 未修复 |
| 3 | generate_reminder_content_async 调用方不兼容新签名 | §21.4 | HIGH | 新发现 |
| 4 | ChatService.__init__ 签名在多处碎片化不一致 | §3/§15/§21.5 | HIGH | 新发现 |
| 5 | create_reminder() 已写 channel，计划指引不准确 | §17 | MEDIUM | 新发现 |
| 6 | AND 去重逻辑下文本检查几乎冗余 | §21.8 | MEDIUM | 设计问题 |
| 7 | meta 访问模式不一致 + 拼写错误 `wetchat` | §4/§21.8 | MEDIUM | 新发现 |
| 8 | `_load_history` 局部参数/实例属性命名冲突 | §15/§21.5 | LOW | 新发现 |
| 9 | execute_scheduled_task 调度入口未追踪 | §13 | LOW | 新发现 |
| 10 | DDL 迁移 engine 来源未说明 | §21.2 | LOW | 新发现 |

## 修缮状况趋势

| 审计轮次 | CRITICAL | HIGH | MEDIUM | LOW |
|----------|----------|------|--------|-----|
| 一审 | 3 | 4 | 5 | 3 |
| 二审 | 3 | 4 | 5 | 2 |
| 三审 | 2 | 2 | 3 | 3 |

趋势下降（二审的 12 个问题中有 10 个被 §21 修复或降级），但 §21 的修复引入了 2 个新 CRITICAL（尤其是 SUBAGENT_BLOCKED_TOOLS 阻断 file_write 这个隐蔽冲突）。

## 关键建议

1. **§21.3 不能用 SUBAGENT_BLOCKED_TOOLS** — 换为仅排除 spawn/end/schedule 的精简列表
2. **同步修正 §4 line 107 的 `.astext`** — 与 §16、§21.8 保持一致
3. **完整追踪 `generate_reminder_content_async` 所有调用方** — 确保 dict 路径也能传递 agent_hash
4. **统一 `ChatService.__init__` 签名** — 在一个位置集中展示，消除碎片化
