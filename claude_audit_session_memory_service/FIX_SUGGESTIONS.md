# Session Memory Service 修改建议 — 具体代码补丁

## 补丁 1：将 session_memory.md 注入系统提示词 (C1)

**文件：** `services/chat_service.py`

在 `build_system_prompt()` 方法中，在长期记忆读取之后添加会话记忆的读取和注入：

```python
# 位置：约第 290 行，在 memory.md 读取之后

# 读取会话记忆（当前会话的上下文笔记）
session_memory = self._read_vfs_file('/workspace/agent/session_memory.md')
if session_memory:
    parts.append(f"【会话笔记】\n{session_memory}")
```

---

## 补丁 2：添加提取互斥锁 (H1)

**文件：** `services/chat_service.py`

在 `__init__` 中添加锁：

```python
# 在 __init__ 末尾添加（约第 122 行之后）
self._session_memory_lock = asyncio.Lock()
```

修改 `_maybe_extract_session_memory`：

```python
async def _maybe_extract_session_memory(self):
    """后置钩子：会话记忆提取（非阻塞，后台执行）"""
    async with self._session_memory_lock:
        try:
            from services.session_memory_service import SessionMemoryService

            svc = SessionMemoryService(agent_hash=self.agent_hash)

            # 检查是否已初始化
            if not self._session_memory_initialized:
                self._session_memory_initialized = svc.is_memory_initialized()

            # 阈值判断
            decision = svc.should_extract(
                messages=self.context.history,
                is_initialized=self._session_memory_initialized,
                last_extract_msg_index=self._session_memory_last_extract_idx,
                tool_calls_since=self._session_memory_tool_calls_since,
            )

            if not decision["should_extract"]:
                logger.debug(
                    "[ChatService] Session memory extraction skipped: %s",
                    decision["reason"]
                )
                return

            logger.info(
                "[ChatService] Triggering session memory extraction: %s",
                decision["reason"]
            )

            # 记录提取前的状态，失败时用于回滚
            prev_tool_calls = self._session_memory_tool_calls_since

            # 执行提取
            success = await svc.extract(self.context.history)

            if success:
                self._session_memory_initialized = True
                self._session_memory_last_extract_idx = len(self.context.history)
                self._session_memory_tool_calls_since = 0
                logger.info("[ChatService] Session memory extraction completed successfully")
            else:
                # 失败时重置计数器以防止立即重试
                self._session_memory_tool_calls_since = 0
                logger.warning("[ChatService] Session memory extraction did not complete")

        except Exception as e:
            self._session_memory_tool_calls_since = 0
            logger.error("[ChatService] Session memory extraction error: %s", e, exc_info=True)
```

---

## 补丁 3：修复 tool_calls 循环中的消息重复 (H2)

**文件：** `services/session_memory_service.py`

将 `extract()` 方法中的消息添加逻辑从循环内移到循环外：

```python
# 替换第 218-251 行

# 执行所有工具调用
tool_results = []
for tc in tool_calls:
    func_name = tc.get("function", {}).get("name", "")
    args_str = tc.get("function", {}).get("arguments", "{}")

    try:
        args = json.loads(args_str)
    except json.JSONDecodeError:
        args = {}

    if func_name == "session_memory_read":
        result = execute_session_memory_read(self.agent_hash)
    elif func_name == "session_memory_write":
        mem_content = args.get("content", "")
        result = execute_session_memory_write(self.agent_hash, mem_content)
        logger.info(
            "[SessionMemory] Write result: %s",
            result[:100]
        )
    else:
        result = f"Error: 未知工具 {func_name}"

    tool_results.append((tc, func_name, result))

# 在循环外统一添加消息（避免重复）
extraction_messages.append({
    "role": "assistant",
    "content": content or None,
    "tool_calls": tool_calls,
})
for tc, func_name, result in tool_results:
    extraction_messages.append({
        "role": "tool",
        "tool_call_id": tc.get("id", ""),
        "name": func_name,
        "content": result,
    })

# 检查是否有写入操作
for tc, func_name, result in tool_results:
    if func_name == "session_memory_write":
        elapsed = time.time() - t0
        logger.info(
            "[SessionMemory] Extraction complete in %.1fs (rounds=%d)",
            elapsed, round_num + 1
        )
        return True
```

---

## 补丁 4：添加内容大小校验 (M6)

**文件：** `services/session_memory_tools.py`

```python
# 在文件顶部添加常量
MAX_SESSION_MEMORY_SIZE = 50 * 1024  # 50KB 上限


def execute_session_memory_write(agent_hash: str, content: str) -> str:
    """写入 session_memory.md（覆写模式）"""
    # 空内容检查
    if not content or not content.strip():
        return "Error: 内容不能为空"

    # 大小限制
    content_bytes = content.encode('utf-8')
    if len(content_bytes) > MAX_SESSION_MEMORY_SIZE:
        return f"Error: 内容过大 ({len(content_bytes)} bytes)，上限为 {MAX_SESSION_MEMORY_SIZE} bytes"

    vfs = VirtualFileSystem(agent_hash=agent_hash)
    return vfs.echo(content, SESSION_MEMORY_FILE_PATH, append=False)
```

---

## 补丁 5：健壮的初始化检查 (M4)

**文件：** `services/session_memory_service.py`

```python
def is_memory_initialized(self) -> bool:
    """检查 session_memory.md 是否已有实际内容"""
    content = execute_session_memory_read(self.agent_hash)

    # 读取失败
    if content is None:
        return False

    # VFS 返回的错误
    if content.startswith("Error:"):
        return False

    # 空内容标记
    stripped = content.strip()
    if not stripped:
        return False

    # 已知的空占位符（支持中英文）
    empty_markers = [
        "(空 — 暂无会话记忆)",
        "(empty — no session memory)",
    ]
    if stripped in empty_markers:
        return False

    return True
```

---

## 补丁 6：添加提取冷却期 (L3)

**文件：** `services/session_memory_service.py`

```python
import time

class SessionMemoryConfig:
    MIN_MESSAGES_TO_INIT = 5
    MIN_MESSAGES_BETWEEN_UPDATES = 3
    MIN_TOOL_CALLS_BETWEEN_UPDATES = 3
    NATURAL_BREAK_MIN_MESSAGES = 2
    MIN_EXTRACTION_INTERVAL = 30  # 最小提取间隔（秒）
```

**文件：** `services/chat_service.py`

在 `__init__` 中添加：

```python
self._session_memory_last_extract_time: float = 0.0
```

在 `_maybe_extract_session_memory` 中添加冷却检查：

```python
import time

# 在阈值判断之前添加冷却检查
now = time.time()
if now - self._session_memory_last_extract_time < SessionMemoryConfig.MIN_EXTRACTION_INTERVAL:
    logger.debug("[ChatService] Session memory extraction skipped: cooldown period")
    return

# ... 阈值判断和提取逻辑 ...

if success:
    # ...
    self._session_memory_last_extract_time = now
```

---

## 补丁 7：添加 asyncio 超时保护 (L2)

**文件：** `services/session_memory_service.py`

```python
import asyncio

async def extract(self, messages: List[Dict]) -> bool:
    # ...
    try:
        from services.llm_service import llm_service

        # 设置超时（60 秒应足够完成读-改-写循环）
        async with asyncio.timeout(60):
            # ... 现有的 LLM 调用和工具执行逻辑 ...
    except asyncio.TimeoutError:
        elapsed = time.time() - t0
        logger.error("[SessionMemory] Extraction timed out after %.1fs", elapsed)
        return False
    except Exception as e:
        # ... 现有异常处理 ...
```

---

## 补丁 8：修复历史裁剪导致的索引失效 (M2)

**文件：** `services/chat_service.py`

当历史被裁剪时，同步调整 `_session_memory_last_extract_idx`：

```python
def _save_conversation(self, user_input: str, response: str):
    # ... 现有逻辑 ...

    # 限制历史长度
    old_length = len(self.context.history)
    if len(self.context.history) > MAX_HISTORY_MESSAGES * 2:
        removed = len(self.context.history) - MAX_HISTORY_MESSAGES * 2
        self.context.history = self.context.history[-MAX_HISTORY_MESSAGES * 2:]
        # 同步调整 session memory 索引
        self._session_memory_last_extract_idx = max(
            0, self._session_memory_last_extract_idx - removed
        )

    # ... 后续逻辑 ...
```

---

## 补丁 9：统一 Web 通道状态追踪 (M3)

**文件：** `services/feclaw_chat_service.py`

`FeClawChatService` 应该复用 `ChatService` 的 `_maybe_extract_session_memory`，而不是重新实现：

```python
# 移除 feclaw_chat_service.py 中的 _maybe_extract_session_memory 方法
# chat_service 实例已经有完整的状态追踪，直接使用它

# 在 chat_stream 中，chat_service.chat() 内部已经调用了 _maybe_extract_session_memory
# 第 251-252 行的重复调用可以移除：
# if getattr(settings, 'SESSION_MEMORY_ENABLED', True):
#     asyncio.create_task(self._maybe_extract_session_memory(session))
```

注意：`chat_service.py` 的 `chat()` 方法在第 215-216 行已经触发了 `_maybe_extract_session_memory`。`feclaw_chat_service.py` 在第 251-252 行再次触发是重复的。但由于 ChatService 每次请求都是新实例，状态不跨请求持久化，这实际上是唯一可用的触发点。

**建议方案**：让 `FeClawChatService` 维护自己的 `ChatService` 长生命周期实例，或将其状态追踪变量提升到 `FeClawChatService` 中。

---

## 补丁 10：提取消息数量与阈值对齐 (M5)

**文件：** `services/session_memory_service.py`

使用更多消息（但设置上限以控制 token 消耗）：

```python
# 替换第 183 行
# 取最近消息，但不少于阈值触发的数量，上限 30 条
min_to_include = max(
    SessionMemoryConfig.MIN_MESSAGES_BETWEEN_UPDATES,
    SessionMemoryConfig.NATURAL_BREAK_MIN_MESSAGES
)
recent_count = min(max(len(messages), min_to_include), 30)
recent_messages = messages[-recent_count:]
conversation_text = self._format_conversation(recent_messages)
```
