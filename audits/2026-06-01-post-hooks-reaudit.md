# 后置钩子三项服务二审报告

**日期**: 2026-06-01
**范围**: 对 `2026-06-01-post-hooks-audit.md` 中 8 项发现的修复状态进行二审，并重新审查 `services/chat_service.py`、`services/session_memory_service.py`、`services/reflection_service.py`、`services/user_profile_service.py`、`services/wechat_channel_service.py`

## 一审发现修复状态

| # | 级别 | 问题 | 状态 | 说明 |
|---|------|------|------|------|
| 1 | 阻断 | `pending_correction` 实例隔离 | ✅ 已修复 | 移至 ChatService 实例属性 (chat_service.py:129) |
| 2 | 阻断 | `reflection_write` 不可执行 | ✅ 已修复 | ReflectionService 改用 `chat_json`，`reflection_tools.py` 已删除 |
| 3 | 重要 | `build_injection` ### 解析边界 | ⚠️ 未修 | user_profile_service.py:407，影响低（有独立 rescan） |
| 4 | 重要 | `_format_conversation` 三份重复 | ✅ 已修复 | 提取到 `services/_format_conversation.py` |
| 5 | 重要 | Unicode 省略号关键词 | ✅ 已修复 | `…` → `...` (user_profile_service.py:42) |
| 6 | 建议 | `pending_correction` 匹配宽松 | ✅ 已修复 | 添加 `len(ct) <= 2` 短 topic 守卫 (chat_service.py:567) |
| 7 | 建议 | `_extraction_counts` 内存增长 | ⚠️ 未修 | session_memory_service.py:86，影响低 |
| 8 | 建议 | session_memory.md 未自动消费 | ⚠️ 未修 | 已知问题，Agent 只是被建议去读取 |

**一审修复评分**: 5/8 已修复 (2 阻断 + 2 重要 + 1 建议)，3 项未修复（均为低影响）

---

## 新发现

### 发现 9（阻断）：ChatService 实例生命周期导致修正注入仍然无法跨请求工作

**涉及文件**: `chat_service.py:129,567,785`, `web_channel_service.py:194`, `wechat_channel_service.py:270`

**问题链**:

```
Request 1:
  web_channel_service.py:194 → chat_service = ChatService(...)   ← 实例 A
  chat_service._pending_correction = None
  chat_service.chat()
    ├─ _build_messages() → _inject_corrections()  ← 读取 A._pending_correction (= None)
    ├─ [agent loop runs...]
    ├─ asyncio.create_task(_maybe_extract_session_memory())  ← 后台任务，捕获 self=A
    │    └─ asyncio.create_task(_run_reflection(...))        ← 嵌套后台任务
    │         └─ A._pending_correction = {...}               ← 写入 A
    └─ yield DONE
  → HTTP Response 已返回
  → 后台任务完成后，实例 A 被 GC                              ← 修正数据丢失

Request 2:
  web_channel_service.py:194 → chat_service = ChatService(...)   ← 实例 B（全新！）
  chat_service._pending_correction = None
  _inject_corrections() → 读到 None → 不注入
```

一审修复将 `pending_correction` 从 `SessionMemoryService` 实例移到 `ChatService` 实例，解决了同一请求内两个不同 Service 实例无法共享状态的问题。但 **`ChatService` 本身也是按请求创建的**（`web_channel_service.py:194`、`wechat_channel_service.py:270`），`_run_reflection` 作为嵌套的 `asyncio.create_task` 后台运行，修正结果写入的是一个即将被 GC 的实例。

**修复方向**: 将 `_pending_correction` 持久化到 VFS 文件（如 `/workspace/agent/reflection.md`），`_inject_corrections` 在每次请求开始前从 VFS 读取。`_extraction_counts` 模块级 dict 已经证明了这种模式在低吞吐量下可行——但 `pending_correction` 需要的是**读写一致性**，而不仅是计数器，因此更合适的是 VFS 持久化。

---

### 发现 10（重要）：WeChat 渠道完全绕过后置钩子

**涉及文件**: `wechat_channel_service.py:380`, `chat_service.py:264-270`

WeChat 渠道的 `stream_response()` 方法**绕过 `chat_service.chat()`**，直接调用 `executor.chat_with_tools(messages)` (line 380)。而所有后置钩子都在 `chat_service.chat()` 内部：

```python
# chat_service.py:264-270  ← WeChat 永远不会执行到这里
if settings.SESSION_MEMORY_ENABLED:
    asyncio.create_task(self._maybe_extract_session_memory())
if getattr(settings, 'USER_PROFILE_ENABLED', True):
    asyncio.create_task(self._maybe_extract_user_profile())
```

同样的，`_build_messages()` → `_inject_corrections()` 也不会被 WeChat 调用（WeChat 在 line 295-348 手动构建了 messages）。

**影响**：
- Session Memory 提取 → WeChat 用户永远不会触发
- User Profile 提取 → WeChat 用户永远不会触发
- Reflection 修正注入 → WeChat 用户永远不会收到

WeChat 是主要用户渠道。这三个后置钩子对 WeChat 用户完全无效。

**修复方向**: 二选一：
- 将后置钩子从 `chat_service.chat()` 移到调用方（Web/WeChat channel 各自调用）
- 让 WeChat channel 也使用 `chat_service.chat()` 而不是直接调用 `executor.chat_with_tools()`

---

### 发现 11（建议）：嵌套 `create_task` 增加调度延迟

**涉及文件**: `chat_service.py:785`

```python
# chat_service.chat() 中：
asyncio.create_task(self._maybe_extract_session_memory())   # ← 第一层

# _maybe_extract_session_memory() 中：
asyncio.create_task(self._run_reflection(self.context.history))  # ← 第二层
```

`_run_reflection` 不需要脱离 `_maybe_extract_session_memory` 独立运行——它只需要在 extract 成功后异步执行。直接用 `await` 可以减少一次事件循环调度，且 if extract 返回 False 时不会启动无用的 reflection 任务。

**建议**: 改为 `await self._run_reflection(self.context.history)`，依赖外层 `create_task` 提供的异步性已经足够。

---

## 修复项详细验证

### 修复 #1: `pending_correction` 实例隔离

**验证通过**。变更如下：
- `chat_service.py:129`: `self._pending_correction = None` 在 `ChatService.__init__` 中
- `chat_service.py:553`: `_inject_corrections` 读取 `self._pending_correction`
- `chat_service.py:823`: `_run_reflection` 写入 `self._pending_correction`
- `session_memory_service.py`: 不再有 `pending_correction` 属性或 `_run_reflection` 方法

**但是**，此修复被新发现 #9 推翻——虽然同请求内已正确，但因为 ChatService 是 per-request 的，跨请求仍然失效。

### 修复 #2: `reflection_write` 不可执行

**验证通过**。变更如下：
- `reflection_service.py`: 完全重写，使用 `llm_service.chat_json()` 替代 `chat_with_tools()`
  两阶段协议：LLM 输出 `search_queries` → 系统执行搜索 → LLM 输出最终 JSON
- `reflection_tools.py`: 已从仓库中删除
- `services/` 目录中无任何文件引用 `reflection_tools`

### 修复 #4: `_format_conversation` 重复

**验证通过**。所有三个服务均从共享模块导入：
```
services/user_profile_service.py:21:  from services._format_conversation import format_conversation
services/session_memory_service.py:17: from services._format_conversation import format_conversation
services/reflection_service.py:16:     from services._format_conversation import format_conversation
```

### 修复 #5: Unicode 省略号

**验证通过**。`user_profile_service.py:42`：`"我对...感兴趣"`（三个 ASCII 句点）

### 修复 #6: 短 topic 守卫

**验证通过**。`chat_service.py:567-568`：
```python
if len(ct) <= 2:
    break
```

---

## 当前架构流（修正后）

```
Web Channel (每请求):
  chat_service = ChatService(...)  ← 新实例
  chat_service.chat()
    ├─ _build_messages()
    │    ├─ _inject_corrections()      ← 读取 self._pending_correction (None，除非有持久化)
    │    └─ [构建消息列表]
    ├─ [agent loop + SSE streaming]
    ├─ _save_conversation()
    ├─ create_task(_maybe_extract_session_memory())    ← 后台
    │    └─ SessionMemoryService.extract()
    │         └─ 写入 session_memory.md (VFS)
    │    └─ maybe_distill_to_longterm()
    │         └─ 写入 memory.md (VFS)
    │    └─ create_task(_run_reflection())              ← 嵌套后台
    │         └─ ReflectionService.check_session_memory()
    │              └─ LLM chat_json + web_search → 输出 JSON
    │         └─ self._pending_correction = {...}        ← 写入本实例（将被 GC）
    ├─ create_task(_maybe_extract_user_profile())       ← 后台
    │    └─ UserProfileService.extract()
    │         └─ 写入 USER.md (VFS)
    └─ yield DONE

WeChat Channel (每请求):                          ← ⚠️ 新增发现
  chat_service = ChatService(...)
  executor = chat_service.executor
  [手动构建 messages]                               ← 绕过 _inject_corrections
  executor.chat_with_tools(messages)                ← 绕过所有后置钩子
  [无 _maybe_extract_session_memory]
  [无 _maybe_extract_user_profile]
```

---

## 核心结论

**一审的两个阻断问题已正确修复**（Reflection 工具协议改为 JSON、correction 存储移到 ChatService），但发现一个更根本的阻塞问题：**`pending_correction` 跟随 per-request 的 ChatService 实例一起被 GC，跨请求修正注入仍然不工作**。

**WeChat 渠道完全绕过后置钩子**——Session Memory、User Profile、Reflection 三项功能对 WeChat 用户均不生效，而 WeChat 是主要用户渠道。这是当前最大的功能缺口。

**建议修复优先级**：
1. WeChat 渠道接入后置钩子（发现 #10，覆盖最大用户群）
2. `pending_correction` 持久化到 VFS（发现 #9，Reflection 闭环）
3. 嵌套 `create_task` 改为 `await`（发现 #11）
4. `build_injection` ### 解析边界（发现 #3，低优先级）
