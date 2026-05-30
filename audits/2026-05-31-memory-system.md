# 记忆系统 — 审计报告

审计日期：2026-05-31

## 审计范围

| 文件 | 角色 |
|------|------|
| `services/session_memory_service.py` | 会话记忆后台提取 + 蒸馏到长期记忆 |
| `services/session_memory_tools.py` | 受限工具定义（read/write session_memory.md） |
| `services/tools/session_tools.py` | Agent 会话管理工具（摘要、存档、加载、搜索） |
| `services/chat_service.py` | ChatService 记忆提取触发 + 记忆注入 system prompt |
| `services/feclaw_chat_service.py` | WeChat/Web 通道记忆提取触发 |
| `services/message_compactor.py` | L2-L4 消息压缩管线 + 压缩前记忆保存 |
| `services/agent_executor.py` | 上下文压缩 + conversation memory 向量注入 |
| `services/workspace_service.py` | 每日记忆文件合并到长期记忆（`sync_daily_memory_to_memory`） |
| `services/agent_init_service.py` | Agent 初始化时创建记忆目录和默认文件 |
| `services/schtasks_service.py` | 定时任务触发每日记忆同步 |
| `services/agent_timer_service.py` | 每 Agent 定期执行记忆同步 |
| `models/database.py` | `ConversationSession` 模型、`memory_sync_at` 字段 |
| `config.py` | `SESSION_MEMORY_ENABLED` 开关 |

---

## 记忆系统整体数据流

```
用户消息 → Agent 回复 → ChatService._save_conversation()
                              │
                     ┌─────── post_hook ───────┐
                     ▼                           ▼
         _maybe_extract_session_memory()    L2-L4 压缩管线
               │ (ChatService)                  │
               │ (FeClawChatService)            ▼
               ▼                     compact() → 触发压缩前记忆保存
     SessionMemoryService.extract()
     - 取最后10条消息
     - LLM + session_memory_write
     - 写入 session_memory.md
               │
               ▼ (每5次提取)
     SessionMemoryService._do_distill()
     - 读取 session_memory.md
     - 读取 memory.md
     - LLM 合并写入 memory.md

Vector 路径：
  end_conversation() → _generate_summary_async()
    → VectorSearchService.index_text() → idx-{hash}-conv

Scheduled 路径：
  agent_timer_service → sync_daily_memory_to_memory()
    → 简单拼接 memory/*.md → memory.md

System Prompt 注入：
  chat_service.build_system_prompt()
    → memory.md → 【长期记忆】
    → session_memory.md → 【会话笔记】（仅提示 Agent 自行 file_read）
```

---

## CRITICAL

### 1. `session_memory.md` 提取后 Agent 从未自动消费

**文件**: `services/chat_service.py:321-322`, `services/tools/base.py:473-521`

SessionMemoryService 将提取结果写入 `/workspace/agent/session_memory.md`，但在 system prompt 构建中从未自动注入其内容。

`chat_service.py` 的做法（L321-322）：
```python
if self._session_memory_initialized or settings.SESSION_MEMORY_ENABLED:
    parts.append(f"【会话笔记】\n当前会话有自动记录的笔记文件，包含近期重要信息。"
                 f"如需了解会话上下文，请使用 file_read 读取 `{session_note_path}`。")
```

这只告诉 Agent "有个文件可以读"，但 Agent 在每次对话开始时**没有自动看到其内容**。等效于要求 Agent 在每次对话中主动猜测是否需要读取 — 这对 LLM 来说是不可靠的。

`AgentToolsServiceBase.build_system_prompt()` (base.py:473-521) 完全不读取 `session_memory.md`，仅注入 `soul.md`、`identity.md`、`user.md`、`memory.md`。

**影响**: 会话记忆系统的大部分价值未被利用。提取消耗了 LLM 调用成本但没有产生实际效益。

### 2. `FeClawChatService` 从不递增 `tool_calls_since` — WeChat/Web 通道阈值逻辑破损

**文件**: `services/feclaw_chat_service.py:108-110, 259-313`

`_session_memory_tool_calls_since` 在 FeClawChatService 中初始化为 0，在提取后重置为 0，但**从未被递增**。对比 `ChatService` 中在每次工具调用时递增（chat_service.py:476）：

```python
# ChatService - 正确
self._session_memory_tool_calls_since += 1

# FeClawChatService - 从未递增
# 只在 init 时设为 0，提取后重置为 0
```

`should_extract()` 的已初始化路径要求 `tool_calls_since >= 3` 才能沿"工具调用阈值"分支触发（session_memory_service.py:134-151）。在 FeClawChatService 中，`tool_calls_since` 永远为 0，所以**WeChat/Web 通道永远不会通过工具调用计数触发提取**，只能走"自然断点"分支（最后一条 assistant 消息 < 100 字符）。

**影响**: WeChat/Web 通道的会话记忆提取频率远低于设计预期，大量对话场景无法触发提取。

---

## HIGH

### 3. 并发覆写 `session_memory.md` — 无锁保护

**文件**: `services/session_memory_service.py:268-269`, `services/session_memory_tools.py:74`

`execute_session_memory_write` 通过 `vfs.echo(content, path, append=False)` 覆写文件。VFS 的 echo 操作不是原子的 — 它是「读取→修改→写入」的 COS 对象覆写。

当 ChatService 和 FeClawChatService 同时为同一 Agent 触发提取时，两个后台 SubAgent 各自调用 LLM、读取 session_memory.md、生成合并内容、写入。后写入者覆盖先写入者的结果。没有任何互斥机制。

```python
# ChatService — asyncio.create_task（fire-and-forget，无 task 引用）
asyncio.create_task(self._maybe_extract_session_memory())

# FeClawChatService — 同样是 fire-and-forget
asyncio.create_task(self._maybe_extract_session_memory(session))
```

### 4. `_extraction_counts` 进程级计数器 — 多 Worker / 重启后丢失

**文件**: `services/session_memory_service.py:85`

```python
_extraction_counts: Dict[str, int] = {}
```

蒸馏周期（每 5 次提取触发一次蒸馏）依赖此模块级字典。问题：

- 多个 uvicorn worker 各有独立计数器，蒸馏周期不可预测
- 服务重启后所有计数器归零，蒸馏周期重置
- 没有持久化，无法追溯提取历史

**影响**: `记忆提取→蒸馏到长期记忆` 的关键闭环不可靠。在高频使用的 Agent 上可能数天不触发蒸馏，在低频 Agent 上可能永远不触发。

### 5. 蒸馏 SubAgent 工具名可能溢出

**文件**: `services/session_memory_service.py:393-433, 465-474`

蒸馏 SubAgent 定义了名为 `file_read` 和 `file_write` 的工具（L393-433），但主 Agent 的工具空间中也存在同名工具（来自 `AIToolsMixin`）。虽然蒸馏使用独立的 LLM 调用（不共享工具注册表），Schema 中 tool name 为 `file_read` 和 `file_write`。

`_do_distill` 的 handler（L465-474）手动执行这些工具：
```python
if func_name == "file_read":
    path = args.get("path", memory_path)
    result = vfs.cat(path)
elif func_name == "file_write":
    path = args.get("path", memory_path)
    write_content = args.get("content", "")
    ...
    result = vfs.echo(write_content, path, append=False)
```

LLM 可能使用非预期的路径（如主 Agent 的 `file_read("/workspace/another_file.md")`），虽然蒸馏 prompt 指示了特定文件，但 LLM 不一定会严格遵守。更严重的是，蒸馏 SubAgent 有权限读取 Agent 工作区的**任何文件**，这不是蒸馏应有的最小权限。

---

## MEDIUM

### 6. `extract()` 仅取最后 10 条消息 — 信息永久丢失风险

**文件**: `services/session_memory_service.py:219`

```python
recent_messages = messages[-10:] if len(messages) > 10 else messages
```

每轮提取只分析最后 10 条消息。如果第 11 条消息之前有重要信息未被上一轮提取捕获（上一轮因阈值不够而未触发），则该信息**永久丢失**。提取器没有滑动窗口覆盖机制。

例如：消息 1-8 触发首次提取（捕获了消息 1-8 中的信息），消息 9-18 中的第 9-10 条包含重要决策。第二次提取只看到消息 9-18 中的后 10 条（消息 9-18），但消息 9-10 已被消息 11-18 挤出窗口。

### 7. `_do_distill` 写入前的内容大小检查在时序列上太晚

**文件**: `services/session_memory_service.py:471-472`

```python
if len(write_content.encode("utf-8")) > MAX_SESSION_MEMORY_SIZE * 5:
    result = f"Error: 内容过大"
```

大小检查在 LLM 已生成完整内容之后才进行。如果 LLM 生成了 300KB 的内容，检查失败，但 API 调用已消耗。应该在构造 prompt 时传递大小约束，而非事后校验。

### 8. `is_memory_initialized()` 依赖中文字符串匹配

**文件**: `services/session_memory_service.py:178-183`

```python
def is_memory_initialized(self) -> bool:
    content = execute_session_memory_read(self.agent_hash)
    if content and not content.startswith("(空") and not content.startswith("Error"):
        return True
    return False
```

检测逻辑依赖 `"(空"` 字符串（来自 `session_memory_tools.py:56` 的 `"(空 — 暂无会话记忆)"`）。如果 prompt 或返回文案修改为英文或中文同义词，此检查即失效。应使用更稳健的机制（如检查文件是否存在且大小 > 0）。

### 9. `sync_daily_memory_to_memory` 简单拼接 — 与蒸馏路径不一致

**文件**: `services/workspace_service.py:209-275`

定时任务路径 (`sync_daily_memory_to_memory`) 使用简单字符串拼接将 `memory/*.md` 全部追加到 `memory.md`：

```python
merged_content += f"\n### {date_str}\n{daily_content}\n"
```

而蒸馏路径 (`_do_distill`) 使用 LLM 进行智能合并（去重、更新过时信息、保持格式）。两条路径并行运行，定时拼接路径会不断追加重复内容，污染 LLM 合并的结果。

### 10. `_verify_summary_with_tools` 中 `os.listdir()` 访问服务器真实文件系统

**文件**: `services/tools/session_tools.py:555-559`

```python
elif func_name == "file_list":
    path = args.get("path", ".")
    try:
        import os
        items = os.listdir(path)    # ← 真实文件系统
        tool_result = "\n".join(items[:20])
```

`_verify_summary_with_tools` 中为 `file_list` 工具执行的是 `os.listdir()` 而非 VFS 操作。LLM 可以指定任意路径（如 `"/etc"`、`"/root"`），直接读取服务器文件系统。

### 11. `end_conversation` 摘要生成使用已弃用的 `asyncio.ensure_future`

**文件**: `services/tools/session_tools.py:174`

```python
asyncio.ensure_future(self._generate_summary_async(session_id, messages_json))
```

`ensure_future` 在 Python 3.10+ 中已弃用。如果协程抛出异常，异常被静默吞掉（没有 `add_done_callback` 错误处理）。

---

## LOW

### 12. `_generate_summary_async` — 摘要向量化无事务保护

**文件**: `services/tools/session_tools.py:240-256`

摘要写入 DB 成功但向量化失败时，`ConversationSession` 记录存在但无法通过向量搜索找到。静默 `pass` 吞掉异常。

### 13. `chat_service.py` L2-L4 压缩与消息提取的交互未定义

`_save_conversation()` 在消息数超过 `MAX_HISTORY_MESSAGES * 2` 时静默丢弃最早的消息（L523-524），并在 token 超过 80K 时触发 L2-L4 压缩（L532-542）。但 `_session_memory_last_extract_idx` 是基于原始消息索引的，消息被丢弃/压缩后该索引失效，后续的 `new_msg_count` 计算可能错误。

### 14. `DEFAULT_MEMORY_HEADER` 魔法字符串未定义位置分散

`workspace_service.py:250` 引用 `DEFAULT_MEMORY_HEADER`，`agent_init_service.py:610` 使用 `DEFAULT_MEMORY_HEADER`。如果两处定义不匹配，会导致初始化检查失效。

### 15. 提取/蒸馏超时配置硬编码

- 提取超时: 60s（session_memory_service.py:200）
- 蒸馏超时: 60s（session_memory_service.py:437）
- 蒸馏最多 2 轮（L438），提取最多 3 轮（L235）

这些值硬编码且无配置项。对于长对话的提取，60s 可能不足；对于短对话，60s 又过长。

### 16. 蒸馏 LLM 每次新建连接 — 无复用

`_do_distill` 每次调用 `llm_service.chat_with_tools()`，没有使用持久化的 HTTP 客户端。高频蒸馏时产生不必要的 TLS 握手开销。

---

## 汇总

| # | 类别 | 问题 | 级别 |
|----|------|------|------|
| 1 | 代码逻辑 | `session_memory.md` 提取后从未自动注入到 system prompt | **CRITICAL** |
| 2 | 代码逻辑 | `FeClawChatService` 不递增 `tool_calls_since` — WeChat 通道阈值破损 | **CRITICAL** |
| 3 | 边界条件 | `session_memory.md` 并发覆写无锁保护 | HIGH |
| 4 | 边界条件 | `_extraction_counts` 进程级计数器 — 多 Worker/重启后丢失 | HIGH |
| 5 | 安全性 | 蒸馏 SubAgent 有权限读取 Agent 工作区任意文件 | HIGH |
| 6 | 边界条件 | `extract()` 仅取最后 10 条消息 — 信息永久丢失风险 | MEDIUM |
| 7 | 一般实践 | `_do_distill` 大小检查在 LLM 生成后才执行 | MEDIUM |
| 8 | 边界条件 | `is_memory_initialized()` 依赖中文字符串匹配 | MEDIUM |
| 9 | 配合质量 | `sync_daily_memory_to_memory` 简单拼接与蒸馏路径冲突 | MEDIUM |
| 10 | 安全性 | `_verify_summary_with_tools` 中 `os.listdir()` 访问真实文件系统 | MEDIUM |
| 11 | 一般实践 | `asyncio.ensure_future` 已弃用 + 无异常处理 | MEDIUM |
| 12 | 边界条件 | 摘要向量化失败静默吞异常 | LOW |
| 13 | 配合质量 | 压缩/丢弃消息使 `last_extract_idx` 失效 | LOW |
| 14 | 一般实践 | `DEFAULT_MEMORY_HEADER` 定义分散 | LOW |
| 15 | 可扩展性 | 提取/蒸馏超时和轮数硬编码 | LOW |
| 16 | 可扩展性 | 蒸馏 LLM 客户端不复用 | LOW |
