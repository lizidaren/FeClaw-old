# Session Memory Service 审计报告

**审计日期：** 2026-05-30
**审计范围：** Agent session_memory_service（会话记忆子代理）全面审计
**涉及文件：**
- `services/session_memory_service.py` — 核心提取引擎
- `services/session_memory_tools.py` — 受限工具定义与执行器
- `services/chat_service.py` — 主要消费方（API 通道）
- `services/feclaw_chat_service.py` — 次要消费方（Web/微信通道）
- `services/virtual_filesystem.py` — VFS 底层（cat/echo）
- `config.py` — 配置项 `SESSION_MEMORY_ENABLED`

---

## 一、架构概述

Session Memory Service 是一个后台会话记忆提取器，参考 Claude Code v2.1.88 架构设计：

```
对话完成 → _maybe_extract_session_memory() [asyncio.create_task 后台]
              │
              ├─ should_extract() 阈值判断
              │    ├─ 首次提取：消息数 >= MIN_MESSAGES_TO_INIT (5)
              │    ├─ 增量更新：新消息 >= 3 且 工具调用 >= 3
              │    └─ 自然断点：最后助手回复无工具调用 且 新消息 >= 2
              │
              └─ extract() LLM 提取
                   ├─ 读取现有 session_memory.md
                   ├─ 格式化最近 10 条消息
                   ├─ 调用 LLM (带受限工具集, 最多 3 轮)
                   └─ LLM 通过 session_memory_write 写入 VFS
```

数据流路径：对话消息 → 阈值判断 → LLM 提取 → VFS `/workspace/agent/session_memory.md`

---

## 二、代码逻辑审查

### 2.1 阈值判断逻辑 (`should_extract`)

**逻辑正确性：基本正确，但存在设计缺陷。**

`chat_service.py:540-557` 中的 `_maybe_extract_session_memory` 调用链：

```python
decision = svc.should_extract(
    messages=self.context.history,       # 内存中的历史消息
    is_initialized=self._session_memory_initialized,
    last_extract_msg_index=self._session_memory_last_extract_idx,
    tool_calls_since=self._session_memory_tool_calls_since,
)
```

`should_extract` 方法本身逻辑清晰：
- 未初始化时：检查总消息数是否 >= 5
- 已初始化时：检查新消息 >= 3 且（工具调用 >= 3 或 自然断点）

但有一个关键问题：`self.context.history` 只包含最多 `MAX_HISTORY_MESSAGES * 2 = 40` 条消息（chat_service.py:491-492 行会裁剪）。这意味着 `last_extract_msg_index` 可能指向已被裁剪掉的消息索引，导致 `new_msg_count` 计算错误。

### 2.2 提取执行逻辑 (`extract`)

**存在一个明确的 BUG。**

`session_memory_service.py:219-251`：

```python
for tc in tool_calls:
    # ... 执行工具 ...
    # 添加 assistant + tool 消息
    extraction_messages.append({
        "role": "assistant",
        "content": content or None,
        "tool_calls": tool_calls,       # ← 整个 tool_calls 列表
    })
    extraction_messages.append({
        "role": "tool",
        ...
    })
```

当 LLM 一次返回多个 tool_calls 时（如同时调用 read + write），assistant 消息会在循环内被重复添加多次。这导致第二轮 LLM 调用收到损坏的对话历史。

### 2.3 消费方的状态追踪

**`chat_service.py`（API 通道）**：有完整的状态追踪（`_session_memory_initialized`, `_last_extract_idx`, `_tool_calls_since`），但无并发保护。

**`feclaw_chat_service.py`（Web/微信通道）**：状态追踪不完整：
- 不追踪 `last_extract_msg_index` 和 `tool_calls_since`（始终传默认值 0, 0）
- 不跨请求持久化 `is_initialized` 状态
- 每次从 `session.messages` 解析消息，但 `should_extract` 用 `last_extract_msg_index=0`，意味着每次都从消息 0 开始计数

---

## 三、安全性审查

### 3.1 竞态条件 — 并发写入冲突 🔴 HIGH

**文件：** `services/chat_service.py:216`, `services/feclaw_chat_service.py:252`
**文件：** `services/session_memory_tools.py:63-66`

两个消费方都使用 `asyncio.create_task` 触发后台提取，且无任何互斥机制：

1. **同一 ChatService 实例内并发**：用户快速连续发送多条消息，前一个 `_maybe_extract_session_memory` 尚未完成时，后一个也已触发。两者可能同时调用 `extract()` → 同时写 `session_memory.md`。
2. **跨通道并发**：同一 Agent 同时通过 API 和 Web 通道接收消息，两个 ChatService 实例可并行触发提取，同时覆写同一文件。
3. **VFS `echo` 非原子操作**：覆写模式 (`append=False`) 先读取旧内容做版本快照，再写入新内容 — 不是原子操作，两个并发写入会互相覆盖。

**影响：** 会话记忆数据丢失或损坏。

### 3.2 工具调用计数器的竞态 🔴 HIGH

**文件：** `services/chat_service.py:444`

```python
self._session_memory_tool_calls_since += 1
```

此计数器在 `_stream_ai_response` 的异步生成器中递增，而 `_maybe_extract_session_memory` 在 `asyncio.create_task` 中读取并可能重置它（`= 0`）。两个协程可能并发访问，无任何锁保护。

### 3.3 无内容校验 — 注入风险 🟡 MEDIUM

**文件：** `services/session_memory_tools.py:63-66`

```python
def execute_session_memory_write(agent_hash: str, content: str) -> str:
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    return vfs.echo(content, SESSION_MEMORY_FILE_PATH, append=False)
```

- `content` 参数直接来自 LLM 输出，无任何校验或清理
- 无大小限制 — LLM 可能生成数 MB 的内容写入 VFS
- VFS `echo` 方法会触发版本快照（`auto_snapshot`），超大内容可能导致存储压力
- 虽然存储为 `.md` 文件（纯文本），但如果这个内容后续被注入到系统提示词中，可能构成提示词注入攻击面

### 3.4 初始化检查的字符串匹配脆弱 🟡 MEDIUM

**文件：** `services/session_memory_service.py:155-160`

```python
def is_memory_initialized(self) -> bool:
    content = execute_session_memory_read(self.agent_hash)
    if content and not content.startswith("(空") and not content.startswith("Error"):
        return True
    return False
```

- 用中文字符串前缀判断文件是否为空，如果 `execute_session_memory_read` 的返回格式发生变化（如改为英文消息），此检查会静默失败
- `not content.startswith("Error")` 会匹配任何非 "Error" 开头的错误消息
- 如果文件内容是 "Error: 权限不足" 或其他错误变体，会被错误地视为"已初始化"

---

## 四、边界情况与可靠性

### 4.1 会话记忆从未被 Agent 消费 🔴 CRITICAL

**文件：** `services/chat_service.py:232-364`

`build_system_prompt()` 构建系统提示词时读取了：
- `/workspace/agent/soul.md` — 人格设定
- `/workspace/agent/identity.md` — 身份配置
- `/workspace/agent/user.md` — 用户信息
- `/workspace/agent/memory.md` — 长期记忆

**但不读取 `/workspace/agent/session_memory.md`。**

Session Memory Service 辛辛苦苦提取的会话记忆写入文件后，从未被注入到 Agent 的系统提示词中。这意味着提取的记忆不会对 Agent 的行为产生任何影响。这是一个严重的设计缺陷 — 整个提取管道缺少"消费"环节。

### 4.2 提取失败后的状态泄漏 🟡 MEDIUM

**文件：** `services/chat_service.py:572-580`

```python
success = await svc.extract(self.context.history)
if success:
    self._session_memory_initialized = True
    self._session_memory_last_extract_idx = len(self.context.history)
    self._session_memory_tool_calls_since = 0
```

当 `extract()` 返回 `False`（提取失败）时：
- 计数器不重置
- `_session_memory_tool_calls_since` 持续累加
- 下一次消息会立即再次满足阈值条件，触发又一次提取
- 如果失败原因是持续性的（如 LLM API 故障），会导致反复重试

### 4.3 历史消息裁剪导致索引失效 🟡 MEDIUM

**文件：** `services/chat_service.py:491-492`

```python
if len(self.context.history) > MAX_HISTORY_MESSAGES * 2:
    self.context.history = self.context.history[-MAX_HISTORY_MESSAGES * 2:]
```

`_session_memory_last_extract_idx` 基于裁剪前的消息索引，裁剪后索引失效。`new_msg_count = len(messages) - last_extract_idx` 会计算出错误的值。

例如：历史有 50 条消息，`last_extract_idx = 45`。裁剪后剩 40 条，`new_msg_count = 40 - 45 = -5`（负数）。

### 4.4 仅取最近 10 条消息进行提取 🟡 MEDIUM

**文件：** `services/session_memory_service.py:183`

```python
recent_messages = messages[-10:] if len(messages) > 10 else messages
```

阈值判断使用完整历史（可能 40+ 条消息），但提取只给 LLM 最近 10 条。如果阈值触发是因为累积了 30 条新消息（比如自然断点迟迟不到），LLM 将只能看到最后 10 条，丢失中间 20 条的上下文。

### 4.5 LLM 返回纯文本而非 tool_calls 🟡 MEDIUM

**文件：** `services/session_memory_service.py:210-216`

```python
if not tool_calls:
    logger.warning(...)
    break
```

如果 LLM 不解调工具调用（某些模型/情况下可能发生），提取静默失败，且不会重试。没有任何机制要求 LLM 必须使用工具。

### 4.6 自然断点启发式粗糙 🟢 LOW

**文件：** `services/session_memory_service.py:137-151`

使用 100 字符阈值判断助手回复是否是"工具调用链中间产物"。一个真正简短但有完整意义的回复（如 "好的，已完成。" 仅 7 个字符）会被误判为 mid-tool-chain，从而阻止自然断点触发。

### 4.7 无提取超时控制 🟢 LOW

**文件：** `services/session_memory_service.py:200-205`

`llm_service.chat_with_tools()` 调用无显式超时。虽然 `chat_with_tools` 内部有 300 秒 HTTP 超时，但如果 LLM API 响应极慢，后台任务可能长时间占用资源。

### 4.8 无提取冷却期 🟢 LOW

没有最小提取间隔。理论上，如果用户快速交替发送短消息和触发工具调用，可能每次对话后都触发提取，导致不必要的 LLM 调用和费用。

---

## 五、一般实践符合度

### 5.1 符合良好实践的部分

| 实践 | 评价 |
|------|------|
| 后台非阻塞执行 (`asyncio.create_task`) | 不阻塞主对话流 |
| 受限工具集（仅 read/write 两个工具） | 最小权限原则 |
| 工具不注册到全局 TOOL_REGISTRY | 防止 Agent 主体误用 |
| LLM 多轮工具调用（最多 3 轮） | 允许 LLM 读-改-写循环 |
| 结构化配置 (`SessionMemoryConfig`) | 阈值集中管理，便于调优 |
| 异常全捕获 (`except Exception`) | 提取失败不影响主对话 |
| 详细日志记录（含耗时统计） | 便于监控和调试 |

### 5.2 不符合良好实践的部分

| 问题 | 建议 |
|------|------|
| 会话记忆提取后不注入系统提示词 | 在 `build_system_prompt()` 中读取并注入 `session_memory.md` |
| 实例变量无并发保护 | 添加 `asyncio.Lock` 保护状态变量 |
| 消费方代码重复（两个 `_maybe_extract_session_memory`） | 将提取逻辑统一到 `SessionMemoryService` 或一个共享辅助函数中 |
| 字符串匹配判断状态 | 使用明确的布尔标志或文件存在性检查 |
| 无单元测试 | `tests/` 目录中无 `test_session_memory*.py` 文件 |
| extract() 内冗余读取 | 方法开头已直接读取 current_memory 并注入 system_prompt，又让 LLM 再调用 session_memory_read |
| VFS 实例每次工具调用新建 | `execute_session_memory_read/write` 每次创建新的 `VirtualFileSystem` 实例，而 `SessionMemoryService.__init__` 中不保存 VFS 实例 |

---

## 六、问题汇总

### CRITICAL (1)

| # | 位置 | 问题 |
|---|------|------|
| C1 | `chat_service.py:232-364` | **session_memory.md 从未被注入 Agent 系统提示词** — 整个提取管道缺少消费环节，提取的记忆不产生任何效果 |

### HIGH (2)

| # | 位置 | 问题 |
|---|------|------|
| H1 | `chat_service.py:444,577` + `feclaw_chat_service.py:252` | **并发写入竞态** — 多个后台任务可同时覆写 session_memory.md，无互斥机制 |
| H2 | `session_memory_service.py:241-248` | **extract() 中 assistant 消息重复追加** — tool_calls 循环内重复添加消息，损坏多轮 LLM 对话历史 |

### MEDIUM (6)

| # | 位置 | 问题 |
|---|------|------|
| M1 | `chat_service.py:572-580` | **提取失败后状态未重置** — 计数器持续累加，导致反复触发提取 |
| M2 | `chat_service.py:491-492` | **历史裁剪使 last_extract_idx 失效** — 裁剪后索引偏移，new_msg_count 计算错误 |
| M3 | `feclaw_chat_service.py:254-281` | **Web 通道状态追踪不完整** — 不追踪 tool_calls_since 和 last_extract_idx |
| M4 | `session_memory_service.py:155-160` | **初始化检查字符串匹配脆弱** — 依赖中文前缀匹配，格式变更即失效 |
| M5 | `session_memory_service.py:183` | **仅取最近 10 条消息** — 与阈值的消息计数不匹配，可能丢失上下文 |
| M6 | `session_memory_tools.py:63-66` | **无内容校验** — LLM 输出直接写入 VFS，无大小/格式验证 |

### LOW (4)

| # | 位置 | 问题 |
|---|------|------|
| L1 | `session_memory_service.py:137-151` | **自然断点启发式粗糙** — 100 字符阈值可能误判 |
| L2 | `session_memory_service.py:200` | **无提取超时** — 依赖底层 HTTP 超时，无应用层超时 |
| L3 | `session_memory_service.py:164-268` | **无提取冷却期** — 高频对话可能触发过多 LLM 调用 |
| L4 | - | **缺少单元测试** — 无 test_session_memory*.py |

---

## 七、修改建议

### 7.1 优先修复：将 session_memory.md 注入系统提示词

在 `chat_service.py:build_system_prompt()` 中添加：

```python
# 读取会话记忆（当前会话的上下文记忆）
session_memory = self._read_vfs_file('/workspace/agent/session_memory.md')
if session_memory:
    parts.append(f"【会话记忆】\n{session_memory}")
```

### 7.2 优先修复：添加提取互斥锁

在 `ChatService.__init__` 中添加：

```python
self._session_memory_lock = asyncio.Lock()
```

在 `_maybe_extract_session_memory` 中使用：

```python
async with self._session_memory_lock:
    # 阈值判断 + 提取逻辑
```

### 7.3 修复 tool_calls 循环中的消息重复

将 assistant/tool 消息的添加移到 `for tc in tool_calls` 循环之外：

```python
# 先执行所有工具调用
results = []
for tc in tool_calls:
    ...
    results.append((tc, result))

# 循环外统一添加消息
extraction_messages.append({
    "role": "assistant",
    "content": content or None,
    "tool_calls": tool_calls,
})
for tc, result in results:
    extraction_messages.append({
        "role": "tool",
        "tool_call_id": tc.get("id", ""),
        "name": tc.get("function", {}).get("name", ""),
        "content": result,
    })
```

### 7.4 提取失败后重置计数器

```python
if success:
    self._session_memory_initialized = True
    self._session_memory_last_extract_idx = len(self.context.history)
    self._session_memory_tool_calls_since = 0
else:
    # 失败时也重置 tool_calls_since，避免立即重试
    self._session_memory_tool_calls_since = 0
```

### 7.5 添加内容校验

在 `execute_session_memory_write` 中：

```python
MAX_MEMORY_SIZE = 50 * 1024  # 50KB 上限

def execute_session_memory_write(agent_hash: str, content: str) -> str:
    if not content or not content.strip():
        return "Error: 内容不能为空"
    if len(content.encode('utf-8')) > MAX_MEMORY_SIZE:
        return f"Error: 内容超过大小限制 ({MAX_MEMORY_SIZE} bytes)"
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    return vfs.echo(content, SESSION_MEMORY_FILE_PATH, append=False)
```

### 7.6 使用更健壮的初始化检查

```python
def is_memory_initialized(self) -> bool:
    content = execute_session_memory_read(self.agent_hash)
    if content is None:
        return False
    if content.startswith("Error:"):
        return False
    # 检查是否有实际内容（排除空模板）
    stripped = content.strip()
    if not stripped or stripped == "(空 — 暂无会话记忆)":
        return False
    return True
```

### 7.7 统一消费方逻辑

将 `_maybe_extract_session_memory` 抽取到 `SessionMemoryService` 中作为公共方法，接受消息列表和状态追踪参数，避免 `chat_service.py` 和 `feclaw_chat_service.py` 中的代码重复。

---

## 八、总结

Session Memory Service 的整体架构设计合理（后台非阻塞提取、受限工具集、多轮 LLM 交互），参考了成熟系统的设计模式。但存在以下关键问题：

1. **最严重的问题是 session_memory.md 提取后从未被消费** — Agent 的系统提示词不包含此文件，使整个提取管道形同虚设。
2. **并发安全缺失** — 多任务并行写同一文件无保护，在中等并发下即可触发数据损坏。
3. **extract() 中存在一处明确的 BUG** — 多 tool_calls 时消息重复添加。
4. **状态管理在边界情况下不可靠** — 历史裁剪使索引失效、失败后计数器泄漏、初始化检查脆弱。

建议按优先级依次修复：C1 → H1/H2 → M1-M6 → L1-L4。
