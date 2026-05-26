# FeClaw 系统可用性与设计一致性评估报告

> 评估日期：2026-05-26 | 评估人：Ambient | 范围：路由、模板、用户流程、设计一致性

---

## 🔴 严重问题（需立即修复）

### 1. `feclaw_chat_ui.py` 是死代码

- **文件**: `routers/feclaw_chat_ui.py` (1102 行)
- **问题**: 该文件注册了 `/chat/` 和 `/chat` 两个路由，但**从未在 `main.py` 或 `routers/__init__.py` 中被 import 或 include**。
- **影响**: 硬编码在 HTML 中的聊天页面不可达。`agent_dashboard.html` 中的「开始对话」链接指向 `/chat/`，但实际由 `feclaw_domain.py` 的 `/chat` 路由处理。
- **修复**: 要么删除此文件，要么将其模板内容移到 `templates/chat.html` 中并注册到 app。

### 2. `agent_dashboard.html` 中的「开始对话」链接断链

- **文件**: `templates/agent_dashboard.html` 第 97 行
- **代码**: `<a href="/chat/" class="action-card">`
- **问题**: 指向的是 feclaw_chat_ui.py 的路由（未注册），而不是 feclaw_domain.py 的 `/chat` 路由。
- **影响**: 从 Agent 控制台无法直接开始对话（除非子域名直接访问 `/chat`）。

### 3. 双份聊天模板冲突

- `templates/agent_chat.html` — 暗色主题，含 LaTeX 支持、SSE+WebSocket 双模式
- `templates/chat.html` — 液态玻璃风格
- `templates/agent_chat.html` 被 `agent_chat` 路由和子域名使用
- `templates/chat.html` 被根域名的 `/chat` 路由使用
- **问题**: 两个模板功能几乎完全相同但视觉完全不同。bug 修复需做两次。

---

## 🟠 中等问题

### 4. 登录模板设计冲突（`login.html`）

`login.html` 用 `{% if is_subdomain %}` 和 `{% else %}` 在一个文件内实现了两套完全不同的登录界面：

| 场景 | 风格 | 认证方式 | CSS 引用 |
|------|------|----------|----------|
| 子域名 (`5178.feclaw...`) | 内联暗色主题 | TOTP 验证码 | 无外部 CSS |
| 根域名 (`feclaw...`) | 液态玻璃风格 | OAuth 跳转 | 6 个 CSS 文件 |

**问题**:
- 一个文件中塞了两套不同的 UI 逻辑，维护困难
- 根域名登录页的 "使用 Platform 账号登录" 按钮在 OAuth 关闭时不可用
- 子域名 TOTP 页面的 "使用 Platform 账号登录" 按钮在 OAuth 关闭时失效 → 用户完全无法登录

### 5. Agent 设置模板命名混乱

- `templates/agent_settings.html` — **液态玻璃导航栏 + 暗色主题内容**（设计杂交）
- `templates/agent_settings_main.html` — **纯暗色主题**（真正的子域名设置）
- `templates/settings.html` — **液态玻璃风格**（根域名设置）

**路由映射**：
- `/agent/{hash}/settings` → `agent_settings.html`
- 子域名 `/settings` → `agent_settings_main.html`

**问题**：`agent_settings.html` 渲染的是玻璃风格导航栏 + 暗色主题内容，是两种设计风格的杂交体。`agent_settings_main.html` 是完整的暗色主题设置页。两者的功能集完全不同——`agent_settings.html` 只包含 Agent 信息和微信绑定，而 `agent_settings_main.html` 包含 Agent 信息、配置管理、微信绑定、TOTP 验证、会话管理五大功能。

### 6. 聊天体验分裂

根域名的 `/chat` → `chat.html`（液态玻璃风格，侧栏在左侧）
子域名的 `/chat` 或 `/agent/{hash}/chat` → `agent_chat.html`（暗色主题风格，侧栏在左侧）

**差异**:
- `agent_chat.html` 有 LaTeX 渲染（KaTeX），`chat.html` 没有
- `agent_chat.html` 支持 WebSocket 模式，`chat.html` 只有 SSE
- 多数用户只会用其中一套，两套功能的演进速度会不同

---

## 🟡 设计一致性问题

### 7. 导航栏的行为不一致

| 模板 | 使用场景 | 导航链接 |
|------|----------|----------|
| `index.html` | 根域名首页 | 登录、控制台、设置 |
| `dashboard.html` | 根域名控制台 | 聊天、文件、控制台、设置 |
| `agent_dashboard.html` | 子域名控制台 | **无导航栏**（只有简单 header） |
| `agent_settings.html` | Agent 设置 | 聊天、文件、控制台、设置（用 `/agent/{hash}/xxx` 路径） |
| `agent_settings_main.html` | 子域名设置 | **无导航栏**（只有 header） |
| `chat.html` | 根域名聊天 | 侧栏 + header，无导航 |
| `agent_chat.html` | 子域名聊天 | 侧栏 + header，无导航 |
| `files.html` | 根域名文件 | 聊天、文件、控制台、设置 |
| `agent_files.html` | 子域名文件 | **无导航栏** |

**影响**: 用户在不同页面间切换的体验不一致。子域名页面没有一致的导航方案。

### 8. 文件管理模板（`agent_files.html`）设计脱节

`agent_files.html` 使用纯白色背景（`background: #f5f5f5`），与 FeClaw 整体的深色/玻璃风格完全不符。看起来像是从旧项目直接复制过来的模板。

---

## 🔵 用户流程问题

### 9. 完整的用户旅程

```
用户访问 feclaw.lizidaren.cn
  → index.html（介绍页，液态玻璃风格）
  → 点击「开始使用」→ /login
      → 如果 OAuth 开启 → 跳转 FirstEntrance Platform
      → 如果 OAuth 关闭 → 死路（没有本地注册/登录入口）
  → 登录后 → /dashboard（控制台，液态玻璃风格）
      → 看到 Agent 列表
      → 点击「对话」→ /chat?agent=X → 跳转到 /agent/{hash}/chat
      → 点击 Agent 卡片 → /agent/{hash}/settings（设计杂交）
  → 通过子域名访问 5178.feclaw.lizidaren.cn
      → /login（TOTP 验证）
      → 验证后 → /agent_dashboard（纯暗色）
      → 开始对话 → /chat/（死链，因为 feclaw_chat_ui.py 未注册）
```

### 10. OAuth / TOTP 认证流程不完整

- OAuth 关闭时（`_oauth_enabled: False`），根域名 `/login` 仍显示 OAuth 跳转页面，无法本地登录
- `login.html` 子域名 TOTP 部分在验证成功后跳转到 `/chat/`，但该路由未注册
- TOTP 验证后的重定向目标是 `/chat/`，但实际上应该去 `/dashboard` 或 `/?token=xxx`

---

## ⚫ 死代码与僵尸内容

### 11. 恢复的旧 UI 文件 (`recovered_old_ui/`)

目录下有 chat.html、files.html、home.html、initialize.html、login.html、settings.html，均为旧版暗色主题。**这些文件完全不被任何路由引用**。如果不再需要应该删除，避免混淆。

### 12. 备份的新 UI 文件 (`backup_new_ui/`)

`backup_new_ui/templates/` 下有 dashboard.html、chat.html、files.html、settings.html。与 `templates/` 下的新 UI 文件类似但略有不同。**这是备份还是废弃的旧版本？** 需要清理。

### 13. 数据库 TOTP 密钥暴露

`console.py` 的 `create_agent` API 直接将 `totp_secret` 返回给前端：

```python
return JSONResponse(content={
    "agent": {
        "totp_secret": agent.totp_secret,
        ...
    }
})
```

然后在 `agent_settings_main.html` 中通过 `/api/console/agents/by-hash/{hash}` 再次获取并展示。这意味着 TOTP 密钥在后端和前端之间明文传输，且在页面中可被查看。虽然 TOTP 的设计目标之一是"共享密钥"，但这仍然是一个安全风险（XSS 攻击者可窃取密钥）。

---

## 🏛️ 架构问题

### 14. JS 代码重复

`templates/chat.html` 和 `templates/agent_chat.html` 的 frontend JS 代码几乎完全相同（sendMessage、SSE 处理、session 管理）。如果有一个 bug 修复，需要同时改两个文件。

**建议**: 将聊天逻辑抽离到 `static/js/chat.js`

### 15. 路由注册顺序

`main.py` 中的路由注册顺序：
```
feclaw_domain → feclaw_chat → workspace → wechat → console
→ user → agent_config_ui → static_site → health → ...
```

`feclaw_chat`（314 行）在 `console`（~1000 行）之前注册，`feclaw_domain`（~700 行）最先注册。`static_site_public` 最后注册。这个顺序看起来 OK，但需要注意 `static_site_public` 的 catch-all 路由（`/{file_path:path}`）可能会拦截预期路由。

### 16. `agent_config_ui.py` 路由路径与文件命名不匹配

`agent_config_ui.py` 注册了 `/console/` 和 `/console/agents/` 路径，但文件名暗示它是"配置 UI"而非"控制台 UI"。实际上它的内容更像一个独立的 Agent 管理控制台（1518 行完整页面），和 `console.py`（API 端点）功能重叠。

**建议**: 重命名为 `console_ui.py` 并合并到 console.py，或者明确划分职责。

---

## 🟣 安全相关问题

### 17. 子域名认证链漏洞

子域名认证流程：
1. 用户访问 `5178.feclaw.lizidaren.cn`
2. 看到 TOTP 登录页
3. 输入 6 位验证码
4. 获取 JWT → 重定向到 `/chat/`

**问题**：
- `/chat/` 不可达（死链），用户被困在登录成功后的页面
- 没有 TOTP 到期/错误重试限制的前端反馈
- verify_agent_totp 的后端实现未审计（但不在本次评估范围内）

### 18. 路径遍历风险

`feclaw_domain.py` 的 `get_signed_url` 有路径遍历检查：
```python
if ".." in body.path or body.path.startswith("/"):
    raise HTTPException(status_code=400, detail="Invalid path")
```

但 `get_file`、`update_file`、`delete_file` 等 API **没有**路径安全检查。任何认证用户可通过 `path=../../../etc/passwd` 来尝试访问 COS 中的任意文件。

---

## 💡 改进建议

### 架构建议

1. **统一模板**：删掉重复的 `chat.html` 对，只用 `agent_chat.html`（功能更完整），通过路由决定渲染哪个
2. **前端 JS 模块化**：将 `chat.js`、`auth.js` 等抽离到 `static/js/`
3. **删除死代码**：清理 `backup_new_ui/`、`recovered_old_ui/`、`feclaw_chat_ui.py`
4. **统一认证入口**：根域名登录页应该智能检测 OAuth 可用性，不可用时提供备用方案（即使只是一个提示）
5. **修复死链**：`/chat/` → `/chat`，修复 agent_dashboard.html 中的链接

### 设计建议

1. **子域名也采用液态玻璃风格**：目前的暗色主题虽然好看，但与根域名的品牌不一致
2. **统一的导航组件**：在所有子域名页面添加一致的导航栏
3. **移动端适配**：agent_files.html、initialize.html 等没有移动端适配

### 优先级排序

| 优先级 | 问题 | 影响 |
|--------|------|------|
| P0 | login 后跳转到死链 (`/chat/`) | 用户无法完成登录流程 |
| P0 | OAuth 关闭时无登录入口 | 根域名完全不可用 |
| P1 | feclaw_chat_ui.py 死代码 | 浪费 1100 行代码 |
| P1 | agent_dashboard `/chat/` 死链 | 用户无法开始对话 |
| P2 | 双份聊天模板 | 维护成本翻倍 |
| P2 | agent_settings 设计杂交 | 品牌不一致 |
| P3 | 旧 UI 备份文件 | 混淆开发者 |
| P3 | 文件 API 缺乏路径安全检查 | 潜在安全风险 |

---

## 路线图建议

```
Phase 1 (修复可用性):
  - 删除 feclaw_chat_ui.py
  - 修复 agent_dashboard.html 中的死链
  - 修复 OAuth 关闭时的登录入口

Phase 2 (统一设计):
  - 合并 chat.html / agent_chat.html → 统一用 agent_chat.html
  - 在子域名页面添加一致的导航栏
  - 统一 agent_settings 到玻璃风格

Phase 3 (清理):
  - 删除 backup_new_ui/ 和 recovered_old_ui/
  - 重命名 agent_config_ui.py → console_ui.py
  - 添加缺少的路径安全检查
  - JS 代码模块化
```
