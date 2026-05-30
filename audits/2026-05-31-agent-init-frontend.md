# Agent 初始化前端 — 审计报告

审计日期：2026-05-31

## 审计范围

| 文件 | 角色 |
|------|------|
| `templates/agent_configure.html` | AI 配置助手页面（双栏：聊天 + 编辑器），核心前端 |
| `templates/dashboard.html` | 控制台 Dashboard，含"创建新 Agent"模态框 |
| `routers/agent_config_chat.py` | DeepSeek SSE 代理 + 搜索代理 |
| `routers/agent_config.py` | AI 生成 persona API + 配置保存 API |
| `routers/agent_config_ui.py` | Console 页面路由（内联 HTML：Agent 列表、创建向导、配置页） |
| `services/agent_init_service.py` | Agent 初始化核心逻辑 |
| `routers/console.py` | Console REST API（创建/初始化） |
| `routers/feclaw_domain.py` (L870-942) | 域名路由中的初始化 API |
| `templates/initialize.html` | TOTP 验证页面 |

## 整体数据流

```
dashboard.html                         /console/agents/new (agent_config_ui.py)
  │                                      │
  ├─ openCreateModal()                   ├─ Step 1: 填写名称
  ├─ submitCreateAgent()                 ├─ Step 2: 选择模板
  │   ├─ POST /api/console/agents        ├─ Step 3: createAgent()
  │   └─ POST /api/console/agents/{id}/      ├─ POST /api/console/agents
  │       initialize                          └─ POST /api/console/agents/{id}/initialize
  │
  └─ redirect → /agent/{hash}/configure ─────────────┘
                                      │
                                      v
                              agent_configure.html
                                      │
                                      ├─ AI 配置助手聊天 (左栏)
                                      │   ├─ POST /api/agent/{hash}/chat (SSE → DeepSeek)
                                      │   ├─ 前端工具: read_file, edit_file, write_file, web_search
                                      │   └─ GET /api/agent/{hash}/search (联网搜索)
                                      │
                                      ├─ 编辑器 (右栏): SOUL.md / identity.md / user.md
                                      │
                                      └─ "完成初始化" → POST /api/agent/{hash}/configure
                                          ├─ 写入 AgentConfig 表 (soul/identity/user/bootstrap)
                                          ├─ 写入 COS VFS
                                          ├─ 标记 configured_at
                                          └─ 若 status=pending → initialize_agent()
```

---

## CRITICAL

### 1. `edit_file` 的 `String.replace()` 只替换首次匹配 — 编辑不完整

**文件**: `templates/agent_configure.html:1421`

```javascript
ta.value = ta.value.replace(edit.oldString, edit.newString);
```

`String.prototype.replace()` 使用字符串作为第一个参数时，只替换**第一次出现**。如果 LLM 发出 `edit_file(old_string="# 标题", new_string="...")` 但 `# 标题` 在文件中出现多次，只有第一次出现会被修改，后续出现保持不变。

同时，LLM 无法知道这次替换是否完整 — `applyEdit` 函数不返回任何反馈给 LLM（只更新 UI），所以 LLM 会认为编辑成功，继续下一步。文件可能处于半修改状态。

**修复方向**: 使用 `replaceAll`（或正则全局替换）；为 `edit_file` 添加 `replace_all` 参数，让 LLM 可以选择全部替换；编辑后在工具结果中报告实际替换次数。

### 2. 聊天历史 + 配置内容明文存储在 localStorage

**文件**: `templates/agent_configure.html:1685-1707`

```javascript
localStorage.setItem(getChatStorageKey(), JSON.stringify(serializable));
```

完整的对话历史（包括 system prompt 中携带的 soul.md / identity.md / user.md 内容）、pending edits、render log 全部序列化到 `localStorage`，无加密、无过期时间。

Agent 配置文件（soul.md 等）可能包含敏感信息：用户的真实身份、学习偏好、Agent 的内部指令。任何能访问浏览器 localStorage 的扩展、脚本或 XSS 都可以读取这些数据。

编辑器内容也有单独的 localStorage key（`config_editor_{hash}`），同样明文存储。

**修复方向**: 对存储内容做最少必要的持久化（如只保存用户消息和 AI 回复文本，不保存完整的 `messages` 数组含 system prompt）；添加 24 小时 TTL；考虑敏感字段脱敏。

### 3. TOTP secret 在创建 Agent 的 API 响应中返回

**文件**: `routers/console.py:78-88`

```python
return JSONResponse(content={
    "status": "success",
    "agent": {
        "id": agent.id,
        "hash": agent.hash,
        "name": agent.name,
        "status": agent.status,
        "totp_secret": agent.totp_secret,  # ← 暴露
        "created_at": agent.created_at.isoformat() if agent.created_at else None
    }
})
```

TOTP secret 是 Agent 子域名登录的凭证种子。在创建 Agent 的 API 响应中直接返回给前端，这意味着：
- 浏览器网络日志中会明文记录 TOTP secret
- 前端 dashboard.html 未使用该值（它只读取 `agent.hash` 和 `agent.id`）
- 不需要该值的调用者也收到了它

该值仅应在 Agent 初始化时由 Agent 自身（通过系统 prompt）知晓，或通过单独的、带二次确认的 API 返回。

**修复方向**: 从 `create_agent` 和 `get_agent_by_hash` 响应中移除 `totp_secret`；提供独立的 `GET /api/console/agents/{id}/totp` 接口，需要额外鉴权。

---

## HIGH

### 4. 创建 Agent 的两步操作无原子性保障

**文件**: `templates/dashboard.html:425-462`, `routers/agent_config_ui.py:755-818`

两个创建入口（dashboard modal 和 `/console/agents/new`）都执行两步：
1. `POST /api/console/agents` → 创建 DB 记录
2. `POST /api/console/agents/{id}/initialize` → 初始化 VFS + 标记 initialized

如果第一步成功、第二步失败（网络断开、COS 故障、服务重启），Agent 处于 `status=pending` 状态，VFS 未创建。前端代码无重试步骤 2 的逻辑 — dashboard 在第二步失败时只显示错误消息，不保留 agent 引用；`/console/agents/new` 会显示重试按钮但重试整个流程（重复创建 agent）。

**修复方向**: 后端提供一个原子化的"创建并初始化"接口；或者前端在第二步失败时保留 agent 引用，提供仅重试初始化的按钮。

### 5. `buildSystemPrompt()` 每轮对话向 DeepSeek 发送完整配置内容

**文件**: `templates/agent_configure.html:808-831`

```javascript
function buildSystemPrompt() {
    const soul = document.getElementById('soulInput').value;
    const identity = document.getElementById('identityInput').value;
    const user = document.getElementById('userInput').value;
    return `...当前配置状态：
- soul.md: ${soul ? '（已有内容，共 ' + soul.length + ' 字）' : '（空）'}
- identity.md: ${identity ? '（已有内容，共 ' + identity.length + ' 字）' : '（空）'}
- user.md: ${user ? '（已有内容，共 ' + user.length + ' 字）' : '（空）'}...`;
}
```

`buildSystemPrompt()` 每轮更新 system message（L1016-1017）。它显示的是字符数而非完整内容 — 这一点是好的。但 `read_file` 工具在 `executeReadFile` 中直接返回 textarea 的完整 value（L1262），这意味着当 LLM 调用 `read_file("soul.md")` 时，完整配置内容作为工具结果发送给 DeepSeek。这不是 bug 是必需行为，但用户应知情。

另外，system prompt 中的 `buildSystemPrompt()` 输出的是字符数而非文件内容（这是对的），但随后的 `chatLoop` 会通过 `read_file` 工具调用把完整内容传给 DeepSeek。

**影响**: 所有配置内容通过 DeepSeek API 传输，需确认 DeepSeek API 的隐私政策是否符合用户预期。

### 6. `agent_config_chat.py` SSE 代理无请求体验证

**文件**: `routers/agent_config_chat.py:61-107`

```python
body = await request.json()
# ...
async def proxy_stream():
    async with httpx.AsyncClient(timeout=120) as client:
        payload = dict(body)
        payload["stream"] = True
        payload.setdefault("model", llm_model)
```

代理将前端发送的整个 `body` 透传给 DeepSeek，包括 `messages`、`tools`、`model` 等。前端发送的 `TOOLS` 定义（L745-805）只包含 4 个工具，但恶意或修改过的客户端可以：
- 注入 system message 覆盖前端定义的约束
- 发送自定义 `tool_calls` 到 DeepSeek
- 修改 `model` 参数

虽然 agent 所有权在 L55-59 做了验证，但请求体内容完全未验证。

**修复方向**: 后端验证 `messages` 不包含 `role: system`（或强制覆盖 system message）；限制 `tools` 为允许的 3 个文件操作工具 + web_search；忽略前端传的 `model`，使用后端配置。

### 7. `save_agent_config` 中 DB 和 COS 写入无事务性

**文件**: `routers/agent_config.py:305-331`

```python
# 写入 DB
agent_init_service._write_config_db(agent_hash, "soul", soul or "")
agent_init_service._write_config_db(agent_hash, "identity", identity or "")
agent_init_service._write_config_db(agent_hash, "user", user_content or "")
agent_init_service._write_config_db(agent_hash, "bootstrap", default_bootstrap)
# ...
agent.configured_at = datetime.utcnow()
db.commit()

# 写入 COS（在 commit 之后）
storage.put_object(f"{cos_base}soul.md", soul.encode("utf-8"))
storage.put_object(f"{cos_base}identity.md", identity.encode("utf-8"))
storage.put_object(f"{cos_base}user.md", user_content.encode("utf-8"))
storage.put_object(f"{cos_base}BOOTSTRAP.md", default_bootstrap.encode("utf-8"))
```

DB 写入在 COS 写入之前 commit。如果 COS 写入失败（网络超时、服务不可用），DB 已提交但 COS 文件未更新，导致：
- 配置页面下次加载时从 DB 读取到新值，但 Agent 运行时从 VFS 读取的是旧值
- `build_system_prompt()` 依赖 COS 文件（根据已有 audit 发现），因此 Agent 使用的是旧配置

**修复方向**: 先写 COS，再 commit DB；或使用补偿逻辑在 COS 失败时 rollback DB。

---

## MEDIUM

### 8. `agent_configure.html` SSE fetch 无超时控制

**文件**: `templates/agent_configure.html:1096-1107`

```javascript
const resp = await fetch(`/api/agent/${AGENT_HASH}/chat`, {
    method: 'POST',
    headers: { ... },
    body: JSON.stringify({ messages, tools: TOOLS, stream: true })
});
```

fetch 没有 `AbortController` 或 timeout。如果 DeepSeek API 挂起或代理超时（120s），浏览器将一直等待。UI 上 `sendBtn` 保持 disabled 状态，用户只能刷新页面。

`chatLoop` 有 `MAX_ITERATIONS = 10` 的上限（L1042），但单次 `streamChat` 调用无超时。

**修复方向**: 添加 `AbortController` 并设置 60s 超时；超时后显示错误消息并恢复 UI。

### 9. `agent_config_ui.py` - `selectTemplate` 使用 `onclick.toString().includes(templateId)` 判断选中

**文件**: `routers/agent_config_ui.py:721-726`

```javascript
function selectTemplate(templateId) {
    selectedTemplate = templateId;
    document.querySelectorAll('.template-option').forEach(el => {
        el.classList.toggle('selected', el.onclick.toString().includes(templateId));
    });
}
```

通过 `onclick` 函数体的字符串表示来判断元素对应的是哪个模板。一旦 `templateId` 值碰巧出现在 `onclick` 函数体内（例如 `'id'` 匹配到 `getElementById`），就会出现多个元素同时显示为 selected。

**修复方向**: 在渲染时为每个 `.template-option` 添加 `data-template-id` 属性，用 DOM 属性而非函数序列化来判断。

### 10. `agent_config_chat.py` 搜索限速用进程内存，多 worker 下失效

**文件**: `routers/agent_config_chat.py:31,121-124`

```python
_search_counts: dict = defaultdict(list)
# ...
_search_counts[user.id] = [t for t in _search_counts.get(user.id, []) if now - t < 60]
if len(_search_counts[user.id]) >= 10:
    raise HTTPException(status_code=429, detail="搜索请求过于频繁，请稍后重试")
```

`_search_counts` 在模块级别，存储在进程内存中。如果使用 `uvicorn --workers 4`，每个 worker 进程有独立的计数器。用户可以通过不同 worker 绕过限速（10 req/min × workers = 实际 40 req/min）。

**修复方向**: 使用 Redis 或数据库计数器；或至少记录此限制在文档中。

### 11. `edit_file` 匹配失败时 LLM 不知道编辑失败

**文件**: `templates/agent_configure.html:1411-1421`

```javascript
const idx = ta.value.indexOf(edit.oldString);
if (idx === -1) {
    // 仅在 UI 显示错误，LLM 不感知
    const errMsg = document.createElement('div');
    errMsg.className = 'message tool';
    errMsg.textContent = '⚠️ 未在 ' + FILE_LABEL_MAP[edit.file] + ' 中找到匹配的原文';
    // ...
}
```

当 `edit_file` 的 `old_string` 未匹配时，错误消息只在 UI 显示，不会作为工具结果返回给 `messages` 数组。LLM 继续执行后续工具调用，不知道编辑失败。这会导致 LLM 基于旧的、未变更的文件内容继续推理。

**修复方向**: 编辑失败时，将错误加入 `messages` 数组作为 tool result，让 LLM 能看到并重新尝试。

### 12. `chatLoop` 每次迭代都更新 system message 而不保留工具调用后的状态

**文件**: `templates/agent_configure.html:1013-1018`

```javascript
if (messages.length === 0) {
    messages.push({ role: "system", content: systemPrompt });
} else {
    // Update system message content to reflect current state
    messages[0] = { role: "system", content: systemPrompt };
}
```

每轮 `sendMessage()` 开始时都会更新 system prompt。如果编辑器内容在工具调用过程中被修改（用户手动编辑或 `applyEdit`），system prompt 会反映最新状态 — 这是正确的。但问题在于，如果 LLM 通过 `web_search` 获取的搜索结果在下一轮 system prompt 更新后丢失了上下文关联，因为 system prompt 重建时丢失了"用户刚刚修改了 soul.md"这类状态信息。

实际上这不算一个严重 bug，但 system prompt 的不断重建可能让 LLM 感到困惑，因为 system prompt 中的"当前配置状态"可能在 LLM 做出 tool_calls 时已经过时。

### 13. localStorage 累积无清理机制

**文件**: `templates/agent_configure.html:1685-1707, 1562-1572`

三个独立的 localStorage key 用于持久化：
- `config_chat_{hash}` — 对话消息
- `config_chat_{hash}_edits` — pending edits
- `config_chat_{hash}_log` — render log
- `config_editor_{hash}` — 编辑器内容

没有存储大小监控，没有 TTL，没有版本迁移。`localStorage` 通常有 5-10MB 限制。长期使用后可能触发 `QuotaExceededError`，代码中用空 catch 块处理：
```javascript
} catch(e) { /* quota exceeded */ }
```

用户会静默丢失聊天历史。

**修复方向**: 添加存储大小估算日志；在超过阈值时清理旧数据而非静默丢弃；添加"清除历史"按钮的确认提示。

### 14. `markdown-it` 从 CDN 加载无 SRI 校验

**文件**: `templates/agent_configure.html:559`

```html
<script src="https://cdn.jsdelivr.net/npm/markdown-it@14/dist/markdown-it.min.js"></script>
```

markdown-it 在服务端渲染配置内容的 Markdown 预览/聊天消息时使用。CDN 脚本无 `integrity` 属性，如果 CDN 被入侵，攻击者可以在 Agent 配置页面执行任意 JavaScript。

**修复方向**: 添加 SRI hash；或将 markdown-it 打包到 static/ 本地文件。

### 15. 三个"创建 Agent"入口 — 流程不一致

存在三个创建入口：
1. **dashboard.html 模态框** — 输入名称 → 创建 → 初始化 → 跳转配置页
2. **/console/agents/new** (agent_config_ui.py) — 输入名称 → 选模板 → 创建 → 初始化 → 显示结果
3. **/dashboard 的 "+" 卡片** — 同 dashboard 模态框

入口 1 和 2 的流程有差异：
- dashboard 模态框创建时不选模板，没有错误重试
- /console/agents/new 可以选择 persona 模板，API 调用 `initialize` 时传入模板 persona（L784），有重试按钮
- dashboard 模态框不传 persona 到 initialize

**修复方向**: 统一为一个入口，或两者保持功能对等。

---

## LOW

### 16. Dashboard 统计数据硬编码占位

**文件**: `templates/dashboard.html:184-247`

```html
<!-- TODO: 以下统计数据为硬编码占位，需接入后端 API 获取真实数据 -->
```

统计卡片中的"总对话"、"Token 使用"、"活跃 Agent"、"文件存储"显示为 `--`，进度条和附属文本（"本月目标: 1,500"、"24 个文件 · 8 个目录"）是硬编码的假数据。`loadDashboard()` 从 `/api/agent/status` 加载但很多字段可能不存在。

**影响**: 用户看到不准确的数据，可能产生误解。

### 17. `agent_configure.html` - `loadConfig` 和 `restoreEditorContent` 的竞态顺序

**文件**: `templates/agent_configure.html:872-874`

```javascript
loadAgentInfo();
restoreEditorContent();
loadConfig();
```

`restoreEditorContent()` 在 `loadConfig()` 之前被调用，后者在服务器返回空内容时不会覆盖 localStorage 数据（L908-909）。这在设计上是正确的 — localStorage 作为草稿缓存。但 `DOMContentLoaded` 回调中同时调用了两次 `restoreEditorContent()`（L844 和 L873），第二次是冗余的。

### 18. `agent_configure.html` - `cancelConfig()` 直接跳转无确认

**文件**: `templates/agent_configure.html:1670-1672`

```javascript
function cancelConfig() {
    window.location.href = `https://${AGENT_HASH}.feclaw.lizidaren.cn`;
}
```

如果用户在编辑器中有未保存的内容，点击"取消"会直接跳转，丢失所有编辑器修改。`clearEditorContent` 有确认框，但 `cancelConfig` 没有。

**修复方向**: 添加 `beforeunload` 事件监听，检测未保存内容。

### 19. `agent_config.py` - `generate-persona` 和 `generate-persona/stream` 代码重复

**文件**: `routers/agent_config.py:52-134` 和 `137-239`

两个端点共享几乎相同的 system prompt 构建逻辑（L81-94 和 L166-179）、特征验证和 API 调用。约 40 行代码重复。

### 20. `agent_configure.html` - Chrome DevTools 调试日志残留

**文件**: `templates/agent_configure.html` 多处

```javascript
console.log('[DEBUG] restoreEditorContent called');
console.log('[DEBUG] loadConfig response:', data.status, 'soul=', (data.soul || '').length);
console.log('[DEBUG] saveEditorContent: soul=' + data.soul.length + ...)
console.log('[DEBUG] restoreEditorContent: key=' + STORAGE_EDITOR_KEY + ' found=' + !!saved);
```

生产环境中残留了大量 `console.log` 调试信息，可能暴露配置内容长度等元数据。

---

## 汇总

| # | 类别 | 问题 | 级别 |
|----|------|------|------|
| 1 | 代码逻辑 | `edit_file` 的 `String.replace()` 仅替换首次匹配 | **CRITICAL** |
| 2 | 安全性 | 聊天历史 + 配置内容明文存储在 localStorage | **CRITICAL** |
| 3 | 安全性 | TOTP secret 在 create API 响应中泄露 | **CRITICAL** |
| 4 | 边界条件 | 创建 Agent 的两步操作无原子性保障，失败后无重试 | HIGH |
| 5 | 安全性 | 完整配置内容通过 `read_file` 工具传至 DeepSeek | HIGH |
| 6 | 安全性 | SSE 代理无请求体验证（可注入 system prompt） | HIGH |
| 7 | 代码逻辑 | DB commit 后 COS 写入失败无法回滚 | HIGH |
| 8 | 边界条件 | SSE fetch 无超时控制，挂起后 UI 无反馈 | MEDIUM |
| 9 | 代码逻辑 | `selectTemplate` 用 `onclick.toString().includes()` 匹配 | MEDIUM |
| 10 | 边界条件 | 搜索限速用进程内存，多 worker 下失效 | MEDIUM |
| 11 | 配合质量 | `edit_file` 匹配失败不通知 LLM | MEDIUM |
| 12 | 一般实践 | localStorage 无大小监控/TTL 清理 | MEDIUM |
| 13 | 安全性 | `markdown-it` CDN 加载无 SRI 校验 | MEDIUM |
| 14 | 配合质量 | 三个创建 Agent 入口流程不一致 | MEDIUM |
| 15 | 配合质量 | Dashboard 统计数据硬编码占位 | LOW |
| 16 | 代码逻辑 | `restoreEditorContent()` 在 DOMContentLoaded 中被调用两次 | LOW |
| 17 | 边界条件 | `cancelConfig()` 无未保存确认 | LOW |
| 18 | 一般实践 | `generate-persona` 两个端点代码重复 ~40 行 | LOW |
| 19 | 一般实践 | Chrome DevTools 调试日志残留 | LOW |
| 20 | 安全性 | `markdown-it` CDN 无 SRI | (合并至 #13) |
