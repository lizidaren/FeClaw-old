# FeClaw Agent 提示词拼接逻辑审计报告

> 审计日期: 2026-05-30
> 审计范围: 系统提示词构建、工具定义、SmartRouter、消息压缩、图片预处理

---

## 一、总览

### 1.1 当前架构

FeClaw Agent 每次对话的系统提示词由 `ChatService.build_system_prompt()` 拼接而成，来源包括 8-12 个 VFS 文件 section、32 个工具定义 schema、SmartRouter 决策注入、向量搜索结果注入、图片预识别描述等。

### 1.2 Token 消耗估算（单次典型对话）

| 组件 | 最少 Tokens | 最多 Tokens | 严重程度 |
|------|------------|------------|----------|
| 时间头部 | 50 | 50 | - |
| soul.md | 30 | 200 | - |
| identity.md | 50 | 300 | - |
| user.md | 20 | 200 | - |
| **memory.md** | 100 | **3000+** | P0 |
| 平台信息 | 100 | 100 | - |
| 工具调用原则 | 150 | 150 | P1 |
| 会话管理提示 | 200 | 200 | P1 |
| 图片处理提示 | 250 | 250 | P1 |
| **技能系统 INDEX** | 150 | 150 | P1 |
| **BOOTSTRAP.md** | 0 | 800 | P0 |
| RAG 向量结果 | 200 | 500 | P2 |
| **系统提示词小计** | **~1300** | **~6000** | |
| | | | |
| **工具定义 (32个)** | 3000 | 3000 | P0 |
| SR 注入/预取/向量 | 300 | 800 | P1 |
| **每次请求固定开销** | **~4600** | **~9800** | |

---

## 二、问题详析

### P0-1: BOOTSTRAP.md 初始化后未清理

**位置**: `services/chat_service.py:335-338`

**现状**:
```python
bootstrap_content = self._read_vfs_file('/workspace/agent/BOOTSTRAP.md')
if bootstrap_content:
    parts.append(f"【初始化引导 — BOOTSTRAP.md】\n{bootstrap_content}")
```

**问题**: BOOTSTRAP.md (~800 tokens) 是初始化引导脚本，文档本身写明"执行完成后删除"。但代码无条件检查文件存在就注入。Agent 初始化完成后若 BOOTSTRAP.md 未被删除（Agent 忘记执行删除步骤），每次对话都会浪费 800+ tokens。

**修复方案**:
1. 在 `build_system_prompt()` 中增加 `agent_status == "pending"` 检查，仅未初始化时注入
2. 在 `agent_init_service.initialize_agent()` 末尾增加显式删除 BOOTSTRAP.md 的逻辑

**预期收益**: 减少 0-800 tokens/请求

---

### P0-2: memory.md 无界增长（反馈循环）

**位置**: `services/chat_service.py:264-266` (加载), `services/agent_executor.py:557-563` (追加)

**现状**:
```python
# chat_service.py - 完整加载
memory_content = self._read_vfs_file('/workspace/agent/memory.md')
if memory_content:
    parts.append(f"【长期记忆】\n{memory_content}")

# agent_executor.py - 压缩时追加
def _append_to_memory(self, content: str):
    self.tools.vfs.echo(content, '/workspace/agent/memory.md', append=True)
```

**问题**: 上下文压缩 → 追加日志到 memory.md → memory.md 变大 → 系统提示词更长 → 更容易触发压缩。形成正反馈循环，memory.md 可无限增长至 3000+ tokens。

**修复方案**:
- 在 `build_system_prompt()` 中对 memory.md 内容做硬截断：只取最后 2000 字符
- 或者：只取最近 3 条压缩记录（按 `## 20XX-` 分割）

**预期收益**: 限制 memory.md 在 ~400 tokens 以内，减少 0-2600 tokens/请求

---

### P0-3: 32 个工具定义全量发送

**位置**: `services/agent_executor.py:565-574` (`_get_tool_definitions`)

**现状**: 全部 32 个工具 schema (~3000 tokens) 在每次 LLM 调用时发送，无论当前对话场景。

工具分布:
- 核心高频 (14): file_read/write/delete/list, edit, bash, web_search, spawn_subagent, read_subagent_log, switch_mode, text_summarize, text_translate, knowledge_get, knowledge_search
- 会话管理 (6): end_conversation, list_conversations, load_conversation, search_sessions, auto_suggest_session, generate_summary
- 后台执行 (4): python_background, python_task_list, python_task_stop, python_task_output
- 定时任务 (3): create_cron_job, list_reminders, cancel_reminder
- 分享/认证 (3): create_share_link, generate_totp, image_generate
- 权限 (2): file_permission_ask, file_permission_list

**修复方案**: 工具分层
- Tier 1 (核心): 始终发送 — file_read, file_write, file_list, file_delete, edit, bash, web_search, spawn_subagent, knowledge_get, knowledge_search, switch_mode
- Tier 2 (按需): 会话/分享/定时/后台执行 — 由 SmartRouter 或系统提示词中的一句话提示决定是否加载
- 在 `AgentExecutor` 中增加 `tool_tiers` 参数控制

**预期收益**: 减少 ~1500 tokens/请求（大部分对话不需要 Tier 2 工具）

---

### P1-4: 系统提示词 Section 无条件加载

**位置**: `services/chat_service.py:246-339`

**问题 Section**:

1. **会话管理提示** (~200 tokens, 行 285-296): 只在用户明确操作会话时需要。可以精简为 1 句话放在系统提示词中。

2. **图片处理提示** (~250 tokens, 行 299-308): 只在用户上传图片时需要。当前每次对话都加载。

3. **技能系统 INDEX** (~150 tokens, 行 311-313): INDEX.md 内容已经说"Skills 按需加载"，但 INDEX 自身仍然占用系统提示词。技能触发条件已写在 Skills 文件本身，INDEX 是纯索引表，可移除。

4. **工具调用原则** (~150 tokens, 行 274-282): 与工具定义中的描述重叠。"必须真实 tool call"、"搜索结果优先于训练记忆"这类指令对现代模型已不再必要。

**修复方案**:
- 移除技能 INDEX section（技能触发条件已在各自 skill 文件中）
- 精简工具调用原则为 1-2 句
- 会话管理、图片处理规则移到对应工具 description 中
- 图片处理规则仅在用户消息包含图片时注入（在 feclaw_chat_service 中追加到 user message）

**预期收益**: 减少 ~500 tokens/请求

---

### P1-5: SmartRouter 人设重复读取

**位置**: `services/smart_router.py:22-59`, `services/agent_executor.py:236-249`

**现状**:
```python
# agent_executor.py - 每次读取 VFS
_soul = self._read_vfs_file("/workspace/agent/soul.md")
if _soul:
    _persona_parts.append(f"人格：{_soul[:200]}")
_persona = "\n".join(_persona_parts) if _persona_parts else None
```

**问题**: soul.md 内容相对稳定，但每次 SmartRouter 调用都重新读取 VFS（I/O 操作）。SR_PROMPT 本身 37 行可精简。

**修复方案**:
- 在 AgentExecutor 中缓存 persona 字符串（实例变量，首次读取后复用）
- SR_PROMPT 从 37 行压缩到 ~20 行

**预期收益**: 减少 I/O 操作，SR_PROMPT 减少 ~150 tokens（小模型侧）

---

### P1-7: 工具描述冗余重复

**位置**: `services/tools/cron_tools.py`, `knowledge_tools.py`, `bash_tools.py`, `file_ops.py`

**具体问题**:

1. **`create_cron_job`** (cron_tools.py): @tool description 多行文本已解释所有参数，docstring 的 Args section 又重复一遍。

2. **`knowledge_search`** (knowledge_tools.py): source 参数可选值 `"public"|"sessions"|"agent"|"all"` 在 @tool description、docstring Args、`:param source:` 三处重复。

3. **`bash`** (bash_tools.py): 单行 description 超过 180 字符，枚举所有白名单命令和 Python 子沙箱说明。

4. **`file_read`** (file_ops.py): description 包含行为指令 "必须使用用户消息中「图片路径:」标注的路径，禁止自己构造路径"，这属于使用规则而非功能描述。

**修复方案**:
- 工具 description 只描述核心功能（1-2 句）
- 参数可选值只在一处声明
- 行为规则移到系统提示词（精简后的 1-2 句）
- bash 的白名单移到系统提示词或精简为 "执行常用 bash 命令"

**预期收益**: 减少 ~500 tokens 工具定义

---

### P2-8: 时间格式化代码重复

**位置**: `services/chat_service.py:212-235`, `services/smart_router.py:105-118`

**问题**: 农历计算逻辑在两处几乎完全相同（~25 行 × 2），应提取为公共函数。

**修复方案**: 在 `services/` 下新增 `time_utils.py`，导出 `format_current_time()` 函数。

**预期收益**: 代码可维护性提升，消除重复。

---

### P2-9: 向量搜索双重注入

**位置**: `services/chat_service.py:316-333` (RAG), `services/agent_executor.py:320-334` (知识库注入)

**问题**: 向量搜索在两处注入系统提示词/用户消息：
1. `build_system_prompt()` 用空查询 `search("")` 搜索最近索引（行 320）
2. `AgentExecutor.chat_with_tools()` 用实际用户消息搜索（行 320-334）

空查询结果相关性无保证，且可能与 AgentExecutor 中的结果重复。

**修复方案**: 移除 `chat_service.py` 中的 RAG 注入（行 316-333），统一由 `AgentExecutor` 负责。

**预期收益**: 减少 ~200-500 tokens 重复内容

---

### P2-10: 压缩摘要提示词冗余

**位置**: `services/message_compactor.py:941-962`

**问题**: `_build_summary_prompt()` 返回的提示词 ~300 tokens，包含 5 条要求和格式说明。

**修复方案**: 精简为 3 条核心要求，删除格式示例。

**预期收益**: 减少 ~150 tokens（仅在压缩时生效，非每次请求）

---

## 三、修改优先级与预期收益

| 优先级 | 修改项 | 预期减少 | 风险 |
|--------|--------|----------|------|
| **P0** | BOOTSTRAP.md 条件注入 | 0-800 | 低 |
| **P0** | memory.md 截断 | 0-2600 | 低 |
| **P0** | 工具分层 | ~1500 | 中 |
| **P1** | Section 精简 | ~500 | 低 |
| **P1** | SR 人设缓存 | ~150 | 低 |
| **P1** | 工具描述去冗余 | ~500 | 低 |
| **P2** | 时间函数提取 | 0 | 极低 |
| **P2** | 向量搜索去重 | ~300 | 中 |
| **P2** | 压缩摘要精简 | ~150 | 低 |
| **合计** | | **~3400-6500** | |

---

## 四、验证方法

1. 在修改前后各选取 3 个典型场景（纯文本对话、带图片解题、会话切换），用 `estimate_tokens()` 计算系统提示词 + 工具定义的 token 数
2. 运行 `pytest tests/` 确保无回归
3. 启动服务，手工发送测试消息验证 Agent 正常响应
4. 观察 Agent 行为：工具调用准确率、回复相关性、上下文记忆保持
