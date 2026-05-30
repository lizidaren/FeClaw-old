# SmartRouter — 审计报告

审计日期：2026-05-31

## 审计范围

| 文件 | 角色 |
|------|------|
| `services/smart_router.py` | SmartRouter 核心：`RouteDecision` dataclass、`SmartRouter` 类、`SR_PROMPT` |
| `services/agent_executor.py` (L200-359) | SR 集成：L0 直接回复、prefetch 执行、rule 注入、thinking 控制 |
| `services/llm_service.py` (L651-690) | `chat_json()` — SR 调用的 JSON 模式 LLM 接口 |
| `routers/wechat.py` (L1033-1125) | 微信图片消息的 SR 并行路径（3D 预识别 + SR 直接回复） |
| `models/agent_profile.py` | `sr_enabled` 字段 |
| `routers/feclaw_domain.py` (L874-928) | SR 开关读写 API (`GET/PUT /api/settings`) |
| `templates/agent_settings_main.html` | SR 开关 UI 复选框 |

## 整体数据流

```
用户消息到达
     │
     ├─ SR disabled → 向量搜索 (min_score=0.5) → 注入知识库 → 主模型
     │
     └─ SR enabled  → 向量搜索并行启动 (min_score=0.0)
                        │
                        ├─ 读取 persona (soul.md)
                        ├─ SmartRouter.route() → LLM 小模型决策
                        │     ├─ direct_reply → 直接回复，取消向量搜索，返回
                        │     ├─ buffer_msg → 发给用户显示
                        │     ├─ prefetch → 并行执行工具，注入为「预取数据」
                        │     ├─ inject_rules → 注入到用户消息末尾
                        │     └─ thinking=true → 主模型 reasoning_effort=high
                        │
                        └─ 等待向量搜索 (timeout 3s) → 注入知识库 → 主模型
```

---

## CRITICAL

### 1. SR 失败时取消向量搜索 — Agent 丢失全部知识库上下文

**文件**: `services/agent_executor.py:262-265`

```python
except Exception as e:
    logger.warning(f"[AgentExecutor] SmartRouter failed: {e}")
    decision = RouteDecision()
    if _vec_task:
        _vec_task.cancel()
```

当 `SmartRouter.route()` 抛异常（Qwen API 故障、网络超时、JSON 解析失败等），不仅回退到空 `RouteDecision()`，还**取消了已经在并行运行的向量搜索任务** (`_vec_task.cancel()`)。

向量搜索已在 L213-224 启动为 `asyncio.create_task`，与 SR 并行。正常情况下 SR 失败不应该影响向量搜索 — 知识库上下文仍然有价值。取消该任务导致该轮对话**完全丢失知识库注入**。

**修复方向**: 移除 `_vec_task.cancel()`，在 SR 失败时仍然等待向量搜索结果并注入。

### 2. 零测试覆盖

**文件**: 整个 `tests/` 目录

SmartRouter 没有任何单元测试或集成测试。搜索所有测试文件，`smart_router`、`SmartRouter`、`RouteDecision`、`sr_enabled`、`prefetch`、`inject_rules` 命中为零。

SR 是一个有多个输出路径（direct_reply、prefetch、inject_rules、thinking、fallback）的 LLM 调用组件，没有测试意味着：
- 回归风险极高
- `_parse_decision` 格式容错能力未验证
- `direct_reply` 的边界条件（内容长度、特殊字符、注入攻击）未验证
- SR 失败→向量搜索取消 的严重 bug 可能是缺少测试的产物

---

## HIGH

### 3. `direct_reply` 直接注入用户可见文本 — 来自未验证的 LLM 输出

**文件**: `services/agent_executor.py:267-272`

```python
if decision.direct_reply:
    if _vec_task:
        _vec_task.cancel()
    yield Step(step_type="final", content=decision.direct_reply)
    return
```

SR 的 L0 `direct_reply` 被直接作为 `final` 步骤返回给用户，不做任何校验：
- 无长度限制（LLM 可生成数千字直接输出）
- 无内容过滤（可能包含不适当内容）
- 无条件 — SR prompt 说仅用于打招呼/图片，但 LLM 可能对任何问题返回 `direct_reply`

同时**取消向量搜索任务** — 如果 SR 误将需要搜索的问题标记为 `direct_reply`，不仅回答错误，且无法补救。

**修复方向**: 添加 `direct_reply` 最大长度限制（如 200 chars），记录所有 `direct_reply` 的日志以便监控误判率。

### 4. `_parse_decision` 对非标准 JSON 类型静默忽略 — 无日志

**文件**: `services/smart_router.py:194-232`

```python
# thinking — 只有 exactly True 才生效
if result.get("thinking") is True:     # ← "true"(str)、1、非零整数 都被忽略
    decision.thinking = True

# buffer_msg — 必须 > 3 chars
if buf and isinstance(buf, str) and len(buf.strip()) > 3:

# prefetch — 每个 item 必须含 tool 字段
if isinstance(item, dict) and item.get("tool"):

# direct_reply — must be non-empty string
if isinstance(raw_reply, str) and raw_reply.strip():
```

所有字段的解析都是**严格类型匹配**，类型不符时静默丢弃，无任何 warning 日志。这意味着 LLM 返回 `{"thinking": "true"}`（字符串而非布尔）时 thinking 不生效，且开发者无从查起。

**修复方向**: 对每个被丢弃的字段记录 `logger.debug`，说明原因和原始值。

### 5. SR 每次调用重新创建 HTTP 客户端 + 读取 VFS soul.md

**文件**: `services/smart_router.py:79-80`, `services/agent_executor.py:240-253`

每次 `SmartRouter()` 实例化时 `self._client = None`（L80），导致每次 `route()` 调用都无法复用 HTTP 连接。同时 `agent_executor.py:240-253` 每次从 VFS/COS 读取 soul.md 获取 persona，产生额外 COS API 调用：

```python
_soul = self._read_vfs_file("/workspace/agent/soul.md")
if _soul:
    _persona_parts.append(f"人格：{_soul[:200]}")
```

这两个 I/O 操作在每次对话的 SR 阶段都会执行，总计 ~14ms COS 延迟 + TLS 握手。

**修复方向**: `SmartRouter` 使用单例 `httpx.AsyncClient`；persona 在 Agent 初始化时缓存到实例属性。

---

## MEDIUM

### 6. SR 调用无超时保护 — 可能阻塞主 Loop

**文件**: `services/smart_router.py:175`, `services/llm_service.py:651-670`

`chat_json()` 方法调用 `self.chat(stream=False)`，但 `llm_service.chat()` 使用共享的 `httpx.AsyncClient`，其 timeout 为 `LLM_TIMEOUT`（来自 config）。如果 Qwen API 挂起 / 慢响应，SR 会阻塞整个 agent executor，直到 timeout。但代码中 SR 路径没有额外的 ask-timeout（不同于向量搜索的 3s `wait_for`）。

**影响**: Qwen 服务降级时，SR 成为 agent 响应链上的阻塞点。

### 7. Prefetch 仅支持 4 种硬编码工具 — SR 可能发出不存在的工具

**文件**: `services/agent_executor.py:302-313`

```python
tool_name = cmd.get("tool", "")
if tool_name in ("web_search", "file_read", "file_list", "knowledge_search") and query:
```

虽然 SR_PROMPT 只列出了这 4 种工具，但 LLM 的输出不可靠 — 它可能幻觉出其他工具名（如 `search`、`read_file`）。这些会被静默忽略，而 SR 日志中 `prefetch=[...]` 显示的工具名与实际执行不一致，增加排查难度。

**修复方向**: SR 返回不在允许列表中的工具名时，记录 warning 日志。

### 8. SR_PROMPT 指示 `knowledge_search` 可以指定 `index`，但 prefetch 执行器忽略

**文件**: `services/smart_router.py:51`, `services/agent_executor.py:302-313`

SR_PROMPT 说：
```
- knowledge_search: 需要教材知识库/学科知识信息时。query用语义明确的自然语言问题，index指定学科(如chemistry/physics/biology)或留空
```

但 `_run_one` 只传递 `{"query": query, **args}`（L308），而 SR 返回的 prefetch 条目结构是 `{"tool": "knowledge_search", "query": "..."}`，不包含 `index` 和 `args` 字段。即使 SR 按 prompt 指示指定了 index，也无法传递到 `execute_tool`。

### 9. `inject_rules` 格式语义不明确 — 可能与 SR buffer_msg 冲突

**文件**: `services/agent_executor.py:319-324`

```python
if decision.inject_rules:
    rules_text = "\n".join(f"- {r}" for r in decision.inject_rules)
    _last = working_messages[-1].copy()
    _last["content"] = _last["content"] + f"\n\n[系统规则]\n{rules_text}"
```

`inject_rules` 注入到用户最后一条消息的末尾，标记为 `[系统规则]`。但整个 system prompt 中已经有多个 `【xxx】` 标记的部分（如「人格设定」、「重要：工具调用原则」），`[系统规则]` 使用不同的括号风格，且直接追加到用户消息中而非 system 消息中。语义上它是"规则"但位置在用户消息里，可能被主模型理解为用户的附言而非系统指令。

### 10. SR 的 `description`/`chat` 接口分离：`route()` 接收 `image_info` 包含 description 但 prompt 未传递

**文件**: `services/smart_router.py:144-148`, `services/smart_router.py:158`

```python
if image_info.get("description"):
    image_text = f"[图片预识别]\n{image_info['description']}\n"
```

这里传入了图片预识别描述，但 SR_PROMPT 中的 `direct_reply` 规则（"用户只发图无文字时使用 direct_reply"）主要是按文字内容判断的。如果图片描述很详细，SR 可能不会触发 `direct_reply`，而是尝试做 prefetch。但图片场景下 prefetch 的价值有限。

### 11. `buffer_msg` 无长度限制

**文件**: `services/smart_router.py:203-206`

```python
buf = result.get("buffer_msg")
if buf and isinstance(buf, str) and len(buf.strip()) > 3:
    decision.buffer_msg = buf.strip()
```

仅要求 > 3 字符，无上限。SR 可能生成数百字的 "缓冲消息"。虽然 SR_PROMPT 说 "10-20字"，但 LLM 不总是遵守。

---

## LOW

### 12. SR PROMT 内嵌中文农历计算 — 代码可维护性差

**文件**: `services/smart_router.py:109-122`

```python
import zoneinfo as _zi, zhdate as _lunar2
_sr_now = datetime.now(_zi.ZoneInfo("Asia/Shanghai"))
_sr_naive = _sr_now.replace(tzinfo=None)
_sr_lc = _lunar2.ZhDate.from_datetime(_sr_naive)
_cn = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"]
# ... 农历日期格式化 ...
```

此代码与 `chat_service.py` 中的农历时间格式化重复（已知审计发现）。应将时间格式化提取为通用工具函数。

### 13. 性能日志用 `logger.warning` 而非 `logger.info`

**文件**: `services/agent_executor.py:260`

```python
logger.warning(f"[PERF] SmartRouter: {time.time()-_sr_t0:.1f}s → thinking={decision.thinking} ...")
```

性能指标应该用 `INFO` 级别。`WARNING` 会污染告警系统。

### 14. `SmartRouter` 每次实例化不重用 HTTP 客户端

`SmartRouter.__init__` 将 `self._client = None`，每次 `route()` 调用重新创建连接。虽然 `llm_service.chat_json()` 使用共享的 `llm_service` HTTP 客户端，但 `SmartRouter._client` 属性本身未被使用 — 它是残留的死代码。

### 15. WeChat 图片路径下 SR `persona` 只传 `_ap.name`

**文件**: `routers/wechat.py:1100`

```python
_persona = f"名称：{_ap.name}" if _ap and _ap.name else None
```

与 `agent_executor.py:240-253` 中的 persona 收集（读取 soul.md 前 200 字符 + agent description）相比，微信路径的 persona 信息量极少。如果 Agent 有详细的人设（soul.md），SR direct_reply 的风格一致性在微信通道中会差于 Web 通道。

---

## 汇总

| # | 类别 | 问题 | 级别 |
|----|------|------|------|
| 1 | 代码逻辑 | SR 失败时取消向量搜索，Agent 丢失全部知识库上下文 | **CRITICAL** |
| 2 | 一般实践 | SmartRouter 零测试覆盖 | **CRITICAL** |
| 3 | 安全性 | `direct_reply` 未验证的 LLM 输出直接返回用户 | HIGH |
| 4 | 边界条件 | `_parse_decision` 静默忽略非标准类型，无日志 | HIGH |
| 5 | 可扩展性 | SR 每次调用重新创建 HTTP 客户端 + 重读 VFS soul.md | HIGH |
| 6 | 边界条件 | SR 调用无超时保护 | MEDIUM |
| 7 | 配合质量 | Prefetch 仅支持 4 种硬编码工具，SR 幻觉的工具名静默丢弃 | MEDIUM |
| 8 | 配合质量 | `knowledge_search` index 参数在 prefetch 路径中不可用 | MEDIUM |
| 9 | 代码逻辑 | `inject_rules` 注入到用户消息末尾，语义上与系统指令混淆 | MEDIUM |
| 10 | 配合质量 | 微信 SR persona 信息量远少于 Web 通道 | MEDIUM |
| 11 | 边界条件 | `buffer_msg` 无长度上限 | MEDIUM |
| 12 | 一般实践 | 农历时间格式化代码重复 | LOW |
| 13 | 一般实践 | 性能指标误用 `logger.warning` | LOW |
| 14 | 一般实践 | `SmartRouter._client` 死代码 | LOW |
| 15 | 配合质量 | 微信 SR persona 过于简略 | LOW |
