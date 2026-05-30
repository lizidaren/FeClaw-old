# Agent 初始化前端 — 修复记录

审计日期：2026-05-31
修复日期：2026-05-31

基于 `2026-05-31-agent-init-frontend.md` 审计报告的修复记录。

## 修复范围

修复 CRITICAL / HIGH / MEDIUM 级别问题。以下问题按用户指示**不处理**：
- #1, #2: localStorage 存储和 DeepSeek 发送 → 预期行为
- #6: SSE 代理请求体验证 → 暂不处理（后端确认无追加内容，纯透传）
- #10: 搜索限速进程内存 → 暂缓
- #15: 三个创建入口不一致 → 暂不处理

---

## CRITICAL 修复

### #1 `edit_file` String.replace() → replaceAll

**文件**: `templates/agent_configure.html:1437`
**修改前**:
```javascript
ta.value = ta.value.replace(edit.oldString, edit.newString);
```
**修改后**:
```javascript
ta.value = ta.value.replaceAll(edit.oldString, edit.newString);
```
`replaceAll` 替换所有匹配项，而非仅首次。ES2021 标准，所有现代浏览器均支持。

---

### #3 TOTP secret 从 API 响应中移除

**文件**: `routers/console.py`

从三个 API 响应中移除 `totp_secret` 字段：
1. Line 85: `POST /api/console/agents` (create_agent) 响应
2. Line 119: `GET /api/console/agents/by-hash/{agent_hash}` 响应
3. Line 273: `GET /api/console/agents/{agent_id}` 响应

---

## HIGH 修复

### #4 创建 Agent 两步操作的初始化重试

**文件**: `templates/dashboard.html`

添加 `doInitializeAgent()` 函数，将创建和初始化逻辑拆分。当 create 成功但 initialize 失败时：
- 保留 `_createAgentRef` 引用
- 显示"重试初始化"按钮
- 点击重试仅执行 init 步骤，不重复 create

### #7 DB/COS 写入顺序调整

**文件**: `routers/agent_config.py:305-318`

修改前：DB 写入（各自内部 commit）→ db.commit() → COS 写入
修改后：**COS 写入先执行** → DB 写入 → db.commit()

COS 写入失败时抛出 502，不执行任何 DB 写入。

---

## MEDIUM 修复

### #8 SSE fetch 添加 AbortController 超时

**文件**: `templates/agent_configure.html`

- `streamChat()` 添加 `AbortController` 和 60s 超时
- fetch 传入 `signal: controller.signal`
- `finally` 中 `clearTimeout(timeoutId)`
- `sendMessage` catch 中识别 `AbortError`，显示"请求超时（60s），请重试"

### #9 selectTemplate 使用 data-template-id

**文件**: `routers/agent_config_ui.py:713-726`

修改前：
```javascript
el.classList.toggle('selected', el.onclick.toString().includes(templateId));
```
修改后：
```html
<div ... data-template-id="${t.id}" onclick="selectTemplate('${t.id}')">
```
```javascript
el.classList.toggle('selected', el.dataset.templateId === templateId);
```

### #11 edit_file 匹配失败通知 LLM

**文件**: `templates/agent_configure.html:1428-1434`

当 `indexOf(oldString) === -1` 时，除了 UI 错误提示，同时向 `messages` 数组推送 tool 结果：
```javascript
messages.push({
    role: "tool",
    content: `编辑失败：未在 ${FILE_LABEL_MAP[edit.file]} 中找到指定的原文。请用 read_file 重新读取文件内容，确认原文后重新编辑。`,
    tool_call_id: edit.toolCallId || ''
});
```
LLM 将在下一轮 `chatLoop` 迭代中看到此错误，可以重新尝试编辑。

### #13 初始化完成后清理 localStorage

**文件**: `templates/agent_configure.html:1653-1656`

`saveConfig()` 成功后，清除所有 localStorage 键：
- `config_chat_{hash}`
- `config_chat_{hash}_edits`
- `config_chat_{hash}_log`
- `config_editor_{hash}`

---

## LOW 修复

### #16 Dashboard 统计数据硬编码占位移除

**文件**: `templates/dashboard.html`

- 移除硬编码的假数据文本（"本月目标: 1,500"、"本月限额: 100M"、"3 个空闲 · 2 个运行"、"24 个文件 · 8 个目录"）
- 替换为 `id="stat-*-hint"` 动态元素
- `loadDashboard()` 从 API 数据填充 hint，API 无数据时清空
