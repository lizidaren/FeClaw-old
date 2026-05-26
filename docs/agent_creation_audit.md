# FeClaw Agent 创建完整流程审计报告

> 审计时间：2026-05-26
> 审计目标：追踪从登录 → 创建 Agent → 配置 Agent → 微信绑定的完整链路
> 审计聚焦：一个新用户能否走通全流程？哪些地方会卡住？

---

## 目录

1. [用户登录流程](#1-用户登录流程)
2. [创建 Agent](#2-创建-agent)
3. [初始化 Agent](#3-初始化-agent)
4. [Agent 配置（Persona / Style / Tools）](#4-agent-配置persona--style--tools)
5. [微信绑定与消息收发](#5-微信绑定与消息收发)
6. [子域名路由（5178.feclaw.lizidaren.cn）](#6-子域名路由5178feclawlizidarencn)
7. [整体风险评估](#7-整体风险评估)

---

## 1. 用户登录流程

### 1.1 两条路径

FeClaw 支持两种登录方式，由 `settings.OAUTH_ENABLED` 控制（`config.py:62-66`）：

```python
# config.py
_oauth_enabled: bool = False  # 默认关闭

@property
def OAUTH_ENABLED(self) -> bool:
    return self._oauth_enabled
```

**路径 A：Platform OAuth（`OAUTH_ENABLED=True` 时）**
- `/api/oauth/login` → 重定向到 Platform 登录页 → Platform 回调 `/api/oauth/callback` →
  换取 userinfo → 创建/更新本地 User → 签发本地 JWT → 302 回前端 `?token=xxx`
- **文件**: `routers/oauth.py`, `services/oauth_service.py`

**路径 B：本地注册/登录（`OAUTH_ENABLED=False` 时）**
- `POST /api/user/register` → 创建 User + 签发 JWT
- `POST /api/user/login` → 验证密码 + 签发 JWT
- **文件**: `routers/user.py`

### ✅ 正常工作

| 项目 | 状态 | 说明 |
|------|------|------|
| OAuth 授权码换 token | ✅ | `oauth_service.exchange_code_for_token()` via httpx |
| Platform JWT 验证 | ✅ | RS256 + JWKS 公钥，含 audience/issuer 校验 |
| 本地 JWT 签发 | ✅ | HS256，含 user_id / 过期时间 |
| OAuth 回调 -> 创建/更新本地用户 | ✅ | 优先按 `platform_user_id` 匹配 |
| Cookie + localStorage 双存 | ✅ | `auth.js:setToken()` 同时写入两者 |
| SSO 同步（子域名） | ✅ | `auth.js` 在子域名检测到无 token 时调用 `/api/auth/sync` |
| TOTP 验证（子域名备用） | ✅ | Agent 独有的 6 位 TOTP 验证 |

### ❌ 阻塞性问题

#### 1.1.1 `OAUTH_ENABLED=True` 时本地登录被阻塞

`routers/user.py:34-46` 和 `routers/user.py:78-90` 中，当 `OAUTH_ENABLED=True` 时，本地注册/登录 API 返回 `403`。

**影响**：如果部署时 `OAUTH_ENABLED=True`，新用户**只能**通过 Platform 登录。本地 `admin/test` 账号也登录不了。对于本地开发来说这是个麻烦——需要在 `.env` 中手动设 `_oauth_enabled=False`。

#### 1.1.2 `auth.js` 中硬编码根域名

`static/js/auth.js`：

```javascript
ROOT_DOMAIN: 'feclaw.lizidaren.cn',
// ...
document.cookie = `feclaw_jwt=${token}; path=/; domain=.feclaw.lizidaren.cn; SameSite=Lax; max-age=${60*60*24*7}`;
```

**影响**：本地开发（localhost）时，`domain=.feclaw.lizidaren.cn` 的 cookie 不会在 `localhost` 上设置。Cookie 写入会静默失败，但 localStorage 同步正常。用户不会察觉，但 SSO 跨子域名 cookie 同步在 localhost 下不可用。

#### 1.1.3 `FECLAW_DOMAIN` 未作为配置暴露给前端

`config.py` 中有 `FECLAW_DOMAIN` 配置，但前端 `auth.js` 硬编码了 `ROOT_DOMAIN`。如果生产域名变更，需要同时改两处。

### ⚠️ 边缘情况与设计问题

#### 1.1.4 OAuth State 存进程内存

`routers/oauth.py:oauth_states = {}` — 所有 OAuth state 存在进程内存中。

```python
# routers/oauth.py:30
oauth_states: Dict[str, Dict[str, Any]] = {}
```

**问题**：
- 如果部署多个 worker（gunicorn uvicorn workers > 1），进程 A 创建的 state，回调可能被进程 B 处理，state 找不到而报错
- 虽然有 TTL 清理（600 秒），但没有幂等处理
- 代码中已有 TODO 注释：`# TODO: 进程内存存储，多 worker 部署需迁移到 Redis/DB`

#### 1.1.5 OAuth 回调后 redirect 的 token 在 URL 中暴露

`routers/oauth.py:135`：

```python
response = RedirectResponse(url=f"{redirect_to}?token={local_jwt}")
```

Token 以 query parameter 形式出现在 URL 中。不过 `auth.js` 会在页面加载后立即从 URL 移除 token（通过 `replaceState`），实际暴露窗口很小。

---

## 2. 创建 Agent

### 2.1 UI 流程

**入口**: `GET /console/agents/new`（`routers/agent_config_ui.py`）

三步向导：
1. 填写 Agent 名称
2. 选择 Persona 模板（default / coding / learning / writing / creative）
3. 自动创建 + 初始化 → 跳转配置页

**前端逻辑**（`agent_config_ui.py` 内联 JS）：

```javascript
const createResponse = await fetch('/api/console/agents', {
    method: 'POST', body: JSON.stringify({ name })
});
const initResponse = await fetch(`/api/console/agents/${agent.id}/initialize`, {
    method: 'POST', body: JSON.stringify({ persona })
});
```

### 2.2 后端实现

**API**: `POST /api/console/agents`（`routers/console.py:41-59`）
→ 调用 `agent_init_service.create_agent()`

**create_agent() 核心逻辑**（`services/agent_init_service.py:141-189`）：

```python
def create_agent(self, db, user_id, name="", ...):
    import secrets
    hash_value = secrets.token_hex(4)  # ← 8 位十六进制！
    
    agent = AgentProfile(
        user_id=user_id,
        hash=hash_value,       # ← 8 位字符串
        # ...
    )
```

### ❌ 阻塞性问题

#### ⛔ **严重 BUG：hash 长度不匹配**（数据库会报错！）

这是整个流程中最致命的 bug。

| 位置 | 值 |
|------|----|
| `AgentProfile.hash` 字段定义 | `Column(String(4), ...)` — **4 字符** |
| `secrets.token_hex(4)` 生成值 | **8 字符**（因为 token_hex 的参数是字节数，4 字节 = 8 hex 字符） |
| 代码注释 | "8 位十六进制（65536 倍于原 4 位）" — 作者认为这是 8 位，但 DAO 定义为 String(4) |

**后果**：当试图将 8 字符的 hash 值插入到 `String(4)` 字段时：
- **SQLite**: 不会报错，但值会被静默截断为前 4 字符，不同 Agent 的 hash 碰撞概率从 1/65536 下降到 ~1/65536（看起来没问题，但如果在截断后的空间里已经存在相同的 4 位前缀，碰撞概率增加）
- **MySQL strict mode**: 会抛出 `Data too long for column` 错误，Agent 创建完全失败

**修复方案**（二选一）：
1. 改模型 `hash = Column(String(8), ...)` — 但会影响所有引用 hash 的地方（子域名路由、TOTP 验证）
2. 改生成 `hash_value = secrets.token_hex(2)` — 生成 4 字符（回到原始设计意图）

#### 2.1.2 Agent 创建不校验同名

用户可以创建多个同名的 Agent（name 字段没有唯一约束），这在 UI 上会显示为多个同名但不同 hash 的 Agent。

### ⚠️ 边缘情况与设计问题

#### 2.1.3 Hash 碰撞概率

代码中有重试机制（`max_attempts=100`），生成新 hash 时检查是否已存在。
- 用 `secrets.token_hex(2)`（4 字符 = 16^4 = 65536 种组合），每新增一个 Agent 碰撞概率显著上升
- 如果有 >300 个 Agent，碰撞概率 >50%（生日问题）
- 适合当前规模（少量 Agent），但扩展性有限

#### 2.1.4 TOTP Secret 生成但不展示给用户

`create_agent()` 调用 `TOTPService.generate_secret()` 生成 TOTP secret，存储在数据库。但在创建流程中，**用户从未获知这个 secret**（不展示 URI/QR）。用户只有在子域名登录时才知道需要 TOTP，但无法获取初始密钥。

---

## 3. 初始化 Agent

### 3.1 流程

**API**: `POST /api/console/agents/{id}/initialize`（`routers/console.py:197-233`）

### 3.2 `initialize_agent()` 做的事情（`services/agent_init_service.py:196-274`）

1. 写入 persona 到 `AgentConfig` 表（key: `agents/{hash}/persona`）
2. 写入 tools 配置到 `AgentConfig` 表
3. 写入 agent 配置（LLM provider, model, context 参数）到 `AgentConfig`
4. 预填 `AgentConfig` 默认值（通过 `agent_tools_service.DEFAULT_CONFIG`）
5. 创建 VFS 目录结构（COS 对象存储）：`workspace/`, `public/`, `memory/`, `agent/`, `agent/memory/`
6. 创建 Agent 元数据文件：`BOOTSTRAP.md`, `soul.md`, `identity.md`, `user.md`, `memory.md`
7. 初始化 `memory/memory.md`
8. 标记 `agent.status = "initialized"`

### ✅ 正常工作

- AgentConfig 表存储正确
- VFS 目录结构建立
- COS 上的元数据文件写入
- 重复初始化检测（已初始化时返回 `already_initialized`）

### ⚠️ 边缘情况与设计问题

#### 3.1.1 重复初始化不完整

```python
if agent.status == "initialized":
    return JSONResponse(content={
        "status": "already_initialized",
        "message": "Agent already initialized",
    })
```

只检查 agent.status 字段。如果 DB 标记为 pending 但 VFS 文件已存在，重复初始化会覆盖 VFS 目录结构，但不会重置已保存的会话记录。

#### 3.1.2 VFS 创建失败不阻塞初始化

```python
if self.storage:
    for dir_name in directories:
        try:
            self.storage.put_object(dir_key, b"")
        except Exception as e:
            logger.warning(f"Failed to create VFS directory {dir_key}: {e}")
```

如果 COS 操作失败，VFS 目录创建失败只记日志，Agent 状态仍然设为 `initialized`。这会导致 Agent 看起来可用，但文件写入/读取全部失败。用户无法从 UI 感知到这个错误。

#### 3.1.3 `agent_init_service.storage` 懒加载可能为 None

```python
@property
def storage(self):
    if self._storage is None:
        try:
            self._storage = StorageService()
        except ValueError as e:
            self._storage = None  # ← 后续所有 VFS 操作静默跳过
```

如果 COS 密钥未配置，StorageService 初始化抛出 ValueError，所有 VFS 操作（目录创建、文件写入、BOOTSTRAP 写入）都会静默跳过。Agent 状态设为 `initialized` 但 VFS 完全不可用。

---

## 4. Agent 配置（Persona / Style / Tools）

### 4.1 配置 UI

**入口**: `GET /console/agents/{agent_id}/config`（`routers/agent_config_ui.py`）

三标签页：
- **Persona**: Markdown 编辑器 + 实时预览 + 模板选择
- **Style**: 五个选项（professional / friendly / casual / formal / creative）
- **Tools**: 按组分组的开关（文件操作、命令执行、网络工具等）

### 4.2 后端 API

- `GET /api/console/agents/{id}/persona` → 读取 AgentConfig 中的 persona
- `GET /api/console/agents/{id}/tools` → 读取 tools 配置
- `GET /api/console/agents/{id}/config` → 读取 config 配置
- `PUT /api/console/agents/{id}/config` → 更新配置（支持 persona/style/tools 三种）

### ✅ 正常工作

| 项目 | 状态 | 说明 |
|------|------|------|
| Persona Markdown 编辑+预览 | ✅ | 使用 `marked.js` 实时渲染 |
| Style 选择与保存 | ✅ | 支持 5 种风格 |
| Tools 分组开关 | ✅ | 列出所有可用工具，按功能分组 |
| 配置验证 | ✅ | 验证 tool 名称合法性、style 有效性 |
| 数据库持久化 | ✅ | 所有配置存 AgentConfig 表 |

### ⚠️ 边缘情况与设计问题

#### 4.1.1 未初始化时配置 API 返回 404

```python
# routers/console.py:338
persona = agent_init_service.load_agent_persona(agent.hash)
if persona is None:
    return JSONResponse(content={"status": "not_found", ...})
```

新增的 Agent（status=pending）尚未初始化，配置 API 返回 404。UI 中 Agent 卡片在 `status=pending` 时只显示"初始化"按钮，不会显示"配置"按钮，所以正常流程中不会进入。但如果手动访问未初始化 Agent 的配置页 URL，会看到空白。

#### 4.1.2 Agent 配置页没有模型选择

Agent 的 LLM 配置（`llm_provider`, `llm_model`）在初始化时从 `settings.AGENT_LLM_PROVIDER` 和 `settings.AGENT_LLM_MODEL` 读取，写入 AgentConfig 表。**UI 上没有提供修改入口**。用户如果希望切换模型，需要通过直接数据库操作或 API 手动修改。

#### 4.1.3 Persona 内容大小未限制

Persona 内容存储在 `AgentConfig.value` 字段（`Text` 类型），没有大小限制。

---

## 5. 微信绑定与消息收发

### 5.1 绑定流程

```
GET /api/wechat/qrcode → 获取 iLink 二维码
轮询 GET /api/wechat/status → 等待扫码
POST /api/wechat/bind → 确认绑定（传入 ilink_user_id/bot_token 等）
```

### 5.2 处理消息的完整链路

```
微信用户发消息
  ↓
SDK 长轮询收到 (wechatbot_sdk)
  ↓
_on_sdk_message() → 构建 msg_dict
  ↓
asyncio.run_coroutine_threadsafe → _handle_message()
  ↓
_handle_message() → 保存 WeChatMessage
  ↓
_on_message() → handle_wechat_message() (routers/wechat.py)
  ↓
查找 WeChatBinding → 获取 agent_hash/user_id
  ↓
stream_ai_service() → ChatService(agent_hash=...) → AgentService.chat_with_tools()
  ↓
send_message() 通过 iLink API 发送回复
```

### ✅ 正常工作

| 项目 | 状态 | 说明 |
|------|------|------|
| iLink 二维码生成 | ✅ | 调用 iLink API 获取 qrcode + token |
| 扫码状态轮询 | ✅ | 5 秒缓存、状态映射 |
| 绑定凭证持久化 | ✅ | SDK 凭证存入 DB WeChatBinding.ilink_token |
| 长轮询消息接收 | ✅ | SDK DatabaseBackedClient + ThreadPoolExecutor |
| 消息历史压缩（地中海式） | ✅ | 超 30 对消息自动压缩 |
| 看门狗自动重启 | ✅ | 检查线程存活并自动恢复 |
| 启动时恢复所有 polling | ✅ | `restore_all_polling()` 扫描所有 active 绑定 |
| 图片去重（VFS） | ✅ | SHA256 去重，避免重复存储 |
| 24 小时不活跃检测 | ✅ | `check_inactive_users()` 接口就绪 |

### ❌ 阻塞性问题

#### 5.1.1 **微信绑定未集成到 Agent 创建/配置 UI**

WeChat 绑定的 API 已完整实现（`routers/wechat.py`, `services/wechat_service.py`），包括 QR 码生成、轮询状态、绑定确认等。但是：

- 旧的 `/console/agents/{id}/config` 页面（`agent_config_ui.py`）**没有任何微信绑定功能**
- 新的模板页面 `agent_settings.html` 和 `agent_settings_main.html` 通过新 UI 路径访问（`/agent/{hash}/settings`）
- 旧控制台 UI `/console/` 没有跳转到新 UI 的引导

一个走 `/console/` 的新用户，创建完 Agent 后，**找不到**微信绑定入口。

**评估**：
- 微信绑定的后端代码完整且健壮
- 但前端集成存在**断层**——旧 UI 和新 UI 是两套系统

#### 5.1.2 微信绑定没有 Agent 多对多支持

`WeChatBinding` 模型绑定到一个 `agent_hash`。但目前没有 API 允许用户在绑定**之前**指定绑定到哪个 Agent。`bind_user()` 直接从 `login_data` 取 `agent_hash`，但新用户不一定会提供。

**影响**：默认绑定未知/空 agent_hash。用户创建新 Agent 后无法通过微信与自己的新 Agent 对话。

### ⚠️ 边缘情况与设计问题

#### 5.1.3 全局 `_login_state` 在多用户下不可靠

`WeChatService` 是单例（`_instance` 模式），`_login_state` 是实例变量。如果有**两个用户同时**进行扫码登录，第二个用户的扫码操作会覆盖第一个用户的 `_login_state`。

**影响范围**：低。微信绑定是一次性操作，在用户数量少的时候问题不大。

#### 5.1.4 初始化时设置消息处理器只有一个

```python
# routers/wechat.py:setup_message_handler()
wechat_service.on_message(wrapped_handler)
```

整个应用只有一套消息处理逻辑（`handle_wechat_message` + `stream_ai_service`）。所有用户的微信消息都走相同的处理逻辑。

---

## 6. 子域名路由（5178.feclaw.lizidaren.cn）

### 6.1 实现方式

URL 解析在 `feclaw_domain.py`：

```python
def extract_hash_from_host(host: str) -> Optional[str]:
    """从域名提取 agent hash，如 b92d.feclaw.chat → b92d"""
    if not host:
        return None
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[0]) == 4:
        try:
            int(parts[0], 16)  # 验证是 16 进制
            return parts[0]
        except ValueError:
            pass
    return None
```

**工作方式**：
1. 用户在浏览器访问 `5178.feclaw.lizidaren.cn`
2. DNS 解析到 FeClaw 的 Nginx/Caddy 反向代理
3. 反向代理将请求转发给 FastAPI（包含 Host header）
4. `feclaw_domain_router` 检测到子域名，提取 `agent_hash = "5178"`
5. 返回对应 Agent 的控制台/聊天页面

### ✅ 正常工作

| 项目 | 状态 | 说明 |
|------|------|------|
| Agent hash 提取 | ✅ | `extract_hash_from_host()` 从 Host header 提取 |
| Agent dashboard | ✅ | `/` 检测到子域名返回 `agent_dashboard.html` |
| Agent 聊天 | ✅ | `/chat` 返回 `agent_chat.html` |
| Agent 文件管理 | ✅ | `/files` 返回 `agent_files.html` |
| Agent 设置（含微信绑定） | ✅ | `/settings` + `/agent/{hash}/settings` |
| SSO 单点登录 | ✅ | cookie 共享 `.feclaw.lizidaren.cn` 域名 |
| TOTP 备用登录 | ✅ | 子域名登录页支持 6 位 TOTP |
| 无效子域名重定向 | ✅ | 非 4 位 hex 子域名 → 302 到主域名 |

### ⚠️ 边缘情况与设计问题

#### 6.1.1 仅限 4 字符子域名

`extract_hash_from_host()` 严格要求 `len(parts[0]) == 4`。3 位或 5 位 hash（如果将来需要扩展）会无法解析，被视为"无效子域名"并被重定向。

#### 6.1.2 Nginx 配置不可见

代码中没有包含反向代理配置（Nginx/Caddy 的 config）。如果用户上线，需要手动配置 DNS 泛域名解析 + 反向代理的泛域名证书。

#### 6.1.3 子域名 Agent 无法切换

子域名固定对应一个 Agent（如 `5178.feclaw.lizidaren.cn` 始终显示 Agent 5178）。如果一个用户有多个 Agent，无法通过子域名访问其他 Agent——需要走 `/agent/{hash}` 路径。

---

## 7. 整体风险评估

### 7.1 新用户完整流程走通性

| 步骤 | 能否走通 | 障碍 |
|------|----------|------|
| 1. 用户访问 FeClaw | ✅ | 主页正常渲染 |
| 2. 登录 | ✅ 有条件 | OAuth 环境需要 Platform 可用；本地环境需要 `OAUTH_ENABLED=False` |
| 3. 点击"创建 Agent" | **❌ 失败** | ⛔ **hash 长度 bug（8 字符 → String(4)）**，DB 写入会截断或报错 |
| 4. 选择名称和模板 | ✅ | UI 正常运行 |
| 5. 初始化 Agent | **❌ 可能失败** | 如果 COS 未配置，VFS 创建静默跳过；Agent 标记为 initialized 但无后端存储 |
| 6. 配置 Persona/Style/Tools | ✅ | 配置 UI 完整可用 |
| 7. 微信绑定 | **❌ 找不到入口** | 旧控制台 `/console/` 没有微信绑定 UI，新 UI 在 `/agent/{hash}/settings` |
| 8. 通过子域名访问 | ✅ | 需要预先配置 DNS 和 Nginx |

### 7.2 严重级别分类

| 严重级 | 问题 | 影响范围 | 修复难度 |
|--------|------|----------|----------|
| **CRITICAL** | hash 长度 bug（8 字符写入 String(4)） | 所有新 Agent 创建 | 低（改一行代码或改模型） |
| **HIGH** | OAuth 状态存进程内存（多 worker 不可用） | 生产多 worker 部署 | 中（移 Redis） |
| **HIGH** | COS 不可用时初始化静默失败 | VFS 依赖的所有功能 | 低（加检查） |
| **MEDIUM** | 微信绑定在旧 UI 没有入口 | 新用户无法绑定微信 | 中（加 UI 入口） |
| **MEDIUM** | auth.js 硬编码域名 | 部署环境变更 | 低（模板化） |
| **LOW** | 全局 _login_state 多用户冲突 | 多人同时扫码绑定 | 低（用 user session 隔离） |
| **LOW** | 无法切换 Agent 模型 | 所有用户 | 低（加 UI 配置项） |
| **LOW** | 无法查看 TOTP 初始密钥 | 需要 TOTP 登录的用户 | 低（初始化时展示 QR） |

### 7.3 结论

**如果修复了 hash 长度 bug 和 VFS 失败检测，新用户就可以完整走通 Agent 创建流程。** 微信绑定入口和 TOTP 密钥展示是体验问题，不是阻塞问题。

核心文件涉及的代码行：
- `services/agent_init_service.py:155` — `secrets.token_hex(4)` 生成 8 位 hash
- `models/agent_profile.py:16` — `hash = Column(String(4), ...)` 字段定义为 4 位
- `services/agent_init_service.py:257-270` — VFS 创建失败静默跳过
- `routers/console.py` — 完整的控制台 API（建议将微信绑定 API 集成到 console UI）
