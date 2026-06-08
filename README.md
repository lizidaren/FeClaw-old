# FeClaw — 你的 AI 学习搭档

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)]()

> **让 AI 的浪潮，惠及每一个学生。**  
> K12 学习场景优化，目前主要针对高考。

FeClaw 是一个专为学习场景设计的 AI 后端服务。它不是又一个 AI 对话网站——它是一套**消息路由 + 持续记忆 + 工具编排**框架，让 AI 能真正记住你的学习进度、按需搜索，而不是每次对话都从零开始。

---

## 目录

- [核心特色](#核心特色)
- [技术架构](#技术架构)
- [快速开始](#快速开始)
- [配置参考](#配置参考)
- [API 概览](#api-概览)
- [认证系统](#认证系统)
- [模型兼容](#模型兼容)
- [部署](#部署)
- [目录结构](#目录结构)
- [许可](#许可)

---

## 核心特色

### 🧠 可持续记忆

不是简单堆砌历史消息——FeClaw 有自动化的记忆提取系统：

```
对话进行中 → 每 N 条消息自动触发提取
                   ↓
           SessionMemoryService（后台异步）
                   ↓
           读 session_memory.md → 分析对话 → 写入更新
                   ↓
           ReflectionService（事实核查）
                   ↓
           发现错误 → 下次对话注入修正
```

- **自动触发**：3 条消息后首次提取，之后每 3 条/3 次工具调用更新一次。自然断点也会触发
- **零干扰**：`asyncio.create_task` 后台运行，不影响主对话流
- **提取内容**：用户偏好、重要决策、修正反馈、任务进度
- **事实核查**：提取后自动用 `web_search` 验证事实性陈述，发现错误在下一轮修正
- **跨会话**：新会话启动时自动加载 `session_memory.md`，保持上下文连续

不需要 Agent 手动记忆——系统自动帮你提炼。

### 🌐 双搜索系统

```
用户提问 → SmartRouter
            ├─ 教材/知识库类 → 内置向量检索（RAG）
            └─ 时事/百度类 → 多源联网搜索（腾讯搜搜 / Kimi / 百度）
```

自动判断查询类型，按需路由。不需要用户手动切换搜索模式。

### 🧩 大小模型混排（大小模型分步混排）

每条消息先由**轻量模型**（如 GLM Flash、DeepSeek-V4-Flash）快速分析意图：

- 简单闲聊 → 小模型直接回复（<1s）
- 需要搜索/查知识库 → 工具调用后返回
- 需要深度推理 → 转发**深度模型**（Kimi K2.5、Claude、DeepSeek-Reasoner）

### 🔑 TOTP Agent 分享

通过 TOTP（Time-based One-Time Password）安全分享 Agent 权限，无需交出平台账号密码：

```
Agent 主人 → 生成 TOTP 验证码 → 发送链接给朋友
                                       ↓
朋友访问 {hash}.feclaw.example.com → 输入验证码 → 取得操作权限
```

实现细节：
- 30 秒滚动间隔，10 窗口滑动校验（±5 分钟有效）
- 每个 Agent 独立的 `feclaw_jwt_totp_{hash}` cookie，支持多 Agent 同时持有
- 安全策略开关 `TOTP_STRICT_OWNERSHIP`：启用时禁止平台用户登录他人 Agent

---

## 技术架构

```
┌──────────┐   ┌──────────┐   ┌──────────┐
│  Web UI  │   │   飞书   │   │   微信   │    ← 消息通道（可扩展）
└────┬─────┘   └────┬─────┘   └────┬─────┘
     └───────────────┼──────────────┘
                     ▼
            ┌──────────────────┐
            │   SmartRouter    │   ← 意图分类 + 路由决策（小模型）
            │  (大小模型混排)   │
            └────────┬─────────┘
                     │
          ┌──────────┼───────────┐
          ▼          ▼           ▼
   ┌──────────┐ ┌──────────┐ ┌──────────┐
   │  主模型   │ │  双搜索   │ │  工具链  │  ← Agent 自行编排
   │ (K2.5 /  │ │ (RAG +    │ │          │
   │  Claude) │ │  联网)    │ │  卷面分析 │
   └──────────┘ └──────────┘ │  代码执行 │
                              │  ...     │
                              └──────────┘
```

### SmartRouter 工作流程

SmartRouter 是 FeClaw 的核心路由层，负责判断每条消息的处理方式：

```python
# 简化的路由逻辑
async def route_message(message, context):
    # 1. 小模型快速分类
    intent = await classify_intent(message, model="glm-flash")  # ~500ms

    if intent == "chitchat":
        return await quick_reply(message)  # 不调大模型
    elif intent == "knowledge":
        docs = await retrieve_knowledge(message)  # RAG
        return await generate_with_context(message, docs)
    elif intent == "search":
        results = await web_search(message)  # 联网
        return await generate_with_context(message, results)
    elif intent == "deep_reason":
        return await deep_think(message, model="kimi-k2.5")  # 转发深度模型
    elif intent == "tool":
        return await execute_tools(message)  # Agent 自行调用工具
```

### 记忆系统实现

记忆通过 `SessionMemoryService` 自动管理，在对话期间异步提取：

```python
# 每 N 条消息后台触发
async def _maybe_extract_session_memory(self):
    svc = SessionMemoryService(agent_hash=self.agent_hash)
    # 1. 读取现有笔记
    existing = svc.read()  # /workspace/agent/session_memory.md
    # 2. LLM 分析近期对话，提取关键信息
    # 3. 写入合并后的笔记
    svc.write(updated_notes)

# 新会话启动时注入
session_note_path = "/workspace/agent/session_memory.md"
if session_memory_initialized:
    parts.append(f"【会话笔记】\n当前会话有自动记录的笔记文件...")
```

- 阈值：3 条消息首次提取，之后每 3 条/3 次工具调用更新
- 自然断点：连续 2 条消息无工具调用也触发
- 非阻塞：`asyncio.create_task` 后台执行

### 认证系统架构

```
┌──────────────┐     ┌──────────────────┐     ┌─────────────────┐
│  Cookie/Header │────→│  JWT 验证中间件   │────→│  主域名 / 子域名   │
│              │     │  (get_user_from_)│     │  权限检查        │
│   feclaw_jwt  │     │      jwt()       │     │                 │
│              │     │                  │     │  agent_hash 匹配 │
│  feclaw_jwt_ │     │  TOTP JWT →      │     │  子域名才放行     │
│  totp_{hash} │     │  agent_hash 校验  │     │                 │
└──────────────┘     └──────────────────┘     └─────────────────┘
```

- `feclaw_jwt` → Platform / 本地 JWT（主域名 + 子域名通用）
- `feclaw_jwt_totp_{hash}` → TOTP JWT（仅对应子域名可用）
- OAuth state 存储在 cookie 中（`oauth_state_{state[:16]}`），非服务器内存，支持热重启

---

## 快速开始

### 前置要求

- Python 3.12+
- pip

### 安装

```bash
git clone https://github.com/lizidaren/FeClaw.git
cd FeClaw
pip install -r requirements.txt
```

### 配置

```bash
cp .env.example .env
```

编辑 `.env`，至少填入：

```ini
JWT_SECRET=your-random-secret-here

# 至少配置一个模型
# DeepSeek
DEEPSEEK_API_KEY=sk-xxx

# 或 GLM
ZHIPU_API_KEY=xxx

# 或 Kimi
MOONSHOT_API_KEY=sk-xxx
```

### 启动

```bash
python3 -m uvicorn main:app --host 0.0.0.0 --port 8080 --reload
```

打开 http://localhost:8080 → 注册账号 → 开始使用。

---

## 配置参考

完整配置项见 [.env.example](.env.example)。

### 必填

| 变量 | 类型 | 说明 |
|------|------|------|
| `JWT_SECRET` | str | JWT 签名密钥，要求长度 >= 16 字符 |

### 模型

| 变量 | 说明 |
|------|------|
| `LLM_API_KEY` | OpenAI 兼容 API Key |
| `LLM_API_BASE` | API Base URL（如 `https://api.deepseek.com/v1`） |
| `LLM_MODEL` | 默认模型名 |
| `SMART_LLM_API_KEY` | 小模型 Key（可省略，默认用 `LLM_API_KEY`） |
| `SMART_LLM_MODEL` | 小模型名（如 `glm-4-flash`） |

也支持按厂商环境变量自动配置：`DEEPSEEK_API_KEY`、`ZHIPU_API_KEY`、`MOONSHOT_API_KEY`、`OPENAI_API_KEY`、`DOUBAO_API_KEY` 等。

### 存储

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `VFS_BACKEND` | `local` | 可选 `local` / `cos` |
| `TENCENT_COS_SECRET_ID` | — | COS SecretId |
| `TENCENT_COS_SECRET_KEY` | — | COS SecretKey |
| `TENCENT_COS_REGION` | `ap-guangzhou` | COS 地域 |
| `TENCENT_COS_BUCKET` | — | COS Bucket 名 |

### 域名

| 变量 | 说明 |
|------|------|
| `FECLAW_DOMAIN` | 主域名（如 `feclaw.example.com`），部署时必填 |
| `FECLAW_CDN_DOMAIN` | CDN 域名 |
| `FECLAW_API_DOMAIN` | API 域名 |

### 搜索

| 变量 | 说明 |
|------|------|
| `TENCENT_SEARCH_API_KEY` | 腾讯搜搜 API Key（轻量搜索） |
| `MOONSHOT_API_KEY` | Kimi API Key（深度搜索，复用模型 Key） |

### 安全

| 变量 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `TOTP_STRICT_OWNERSHIP` | bool | `True` | 严格模式：TOTP 只能登录自己拥有的 Agent；`False` 则允许登录任意 Agent |

---

## API 概览

| 分类 | 方法 | 路径 | 说明 |
|------|------|------|------|
| **用户** | POST | `/api/user/register` | 注册 |
| | POST | `/api/user/login` | 登录，返回 JWT |
| | POST | `/api/user/change-password` | 修改密码 |
| **OAuth** | GET | `/api/oauth/login` | OAuth/OIDC 登录 |
| | GET | `/api/oauth/callback` | OAuth 回调 |
| | POST | `/api/oauth/logout` | OAuth 退出 |
| | GET | `/api/oauth/me` | 当前用户信息 |
| **TOTP** | POST | `/api/totp/verify` | TOTP 验证 |
| | POST | `/api/totp/generate` | 生成 TOTP 分享链接 |
| **对话** | POST | `/api/chat/stream` | 流式对话（SSE） |
| | WS | `/api/chat/ws` | WebSocket 对话 |
| | GET | `/api/chat/sessions` | 历史会话列表 |
| | GET | `/api/chat/sessions/{id}` | 会话详情 |
| | DELETE | `/api/chat/sessions/{id}` | 删除会话 |
| **Agent** | GET | `/api/agent/info` | Agent 详情（含 TOTP secret） |
| | GET | `/api/agent/{hash}/config` | Agent 配置 |
| | POST | `/api/agent/{hash}/configure` | 保存配置 |
| | POST | `/api/agent/{hash}/generate-persona` | 生成人格 |
| | GET | `/api/console/agents` | 列出 Agent |
| | GET | `/api/console/status` | 控制台状态 |
| **认证** | GET | `/api/auth/options` | 登录选项 |
| | GET | `/api/auth/sync` | SSO 同步 |
| **App** | GET | `/api/apps` | 列出 App |
| | POST | `/api/apps/register` | 注册 App |
| | DELETE | `/api/apps/{id}` | 删除 App |


## 模型兼容

FeClaw 兼容任何实现以下协议之一的 LLM API：

### OpenAI 兼容协议

支持标准 `chat/completions` 接口的厂商：

| 厂商 | Base URL | 典型模型 |
|------|----------|----------|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat`、`deepseek-reasoner` |
| 智谱 (Zhipu) | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-flash`、`glm-4-plus` |
| Kimi (Moonshot) | `https://api.moonshot.cn/v1` | `kimi-k2.5` |
| 豆包 (Doubao) | `https://ark.cn-beijing.volces.com/api/v3` | `doubao-seed-2-0` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o` |
| 任意兼容 | 自行配置 | 任意 |

### Anthropic 协议

Anthropic Messages API，通过环境变量切换：

| 厂商 | Base URL | 典型模型 |
|------|----------|----------|
| MiniMax | `https://api.minimaxi.com/anthropic` | `M2.7` |
| 无问芯穹 | `https://cloud.infini-ai.com/maas/coding` | `kimi-k2.5`、`glm-5` |
| 百度千帆 | `https://qianfan.baidubce.com/anthropic/coding` | `GLM-5`、`DeepSeek` |

---

## 部署

### 生产启动

```bash
cd /path/to/FeClaw
nohup python3 -m uvicorn main:app \
    --host 0.0.0.0 --port 8080 \
    --workers 2 \
    --loop asyncio \
    > /tmp/feclaw.log 2>&1 &
```

### Nginx 反向代理

```nginx
server {
    listen 443 ssl;
    server_name feclaw.example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # WebSocket 支持
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
```

### 子域名通配符

如需 Agent 子域名（`{hash}.feclaw.example.com`），需将 `*.feclaw.example.com` 指向同一后端，并在 Nginx 中配置通配符虚拟主机或 CDN 泛解析。

---

## 目录结构

```
FeClaw/
├── main.py                 # 应用入口 + 路由注册
├── config.py               # Pydantic Settings 配置定义
├── .env.example            # 配置模板（注释完整）
├── requirements.txt        # Python 依赖
│
├── routers/                # HTTP 路由层
│   ├── feclaw_domain.py    # 核心路由：聊天/Agent/OAuth/TOTP
│   ├── feclaw_chat.py      # 对话 API（SSE + WebSocket）
│   ├── oauth.py            # OAuth/OIDC
│   ├── user.py             # 用户注册/登录/修改密码
│   ├── console.py          # 控制台 API
│   ├── agent_config.py     # Agent 配置 API
│   ├── apps_gateway.py     # App 系统
│   └── ...
│
├── services/               # 业务逻辑层（50+ 模块）
│   ├── chat_service.py     # 对话引擎（流式 SSE）
│   ├── smart_router.py     # 智能路由（意图分类 + 任务分发）
│   ├── session_memory_service.py  # 会话记忆自动提取
│   ├── reflection_service.py      # 对话事实证明核查
│   ├── totp_service.py     # TOTP 生成/验证/签发
│   ├── oauth_service.py    # OAuth/OIDC 客户端
│   ├── agent_executor.py   # Agent 执行引擎
│   ├── agent_init_service.py   # Agent 初始化
│   ├── search_service.py   # 搜索服务抽象
│   ├── embedding_service.py     # 向量嵌入
│   ├── vector_search_service.py # 向量检索
│   ├── llm_service.py      # LLM 调用封装
│   ├── virtual_filesystem.py    # 虚拟文件系统
│   ├── web_channel_service.py   # Web 消息通道
│   ├── apps_service.py     # App 路由管理
│   ├── permission_service.py    # 文件权限
│   ├── tools/              # Agent 工具函数
│
├── models/                 # SQLAlchemy 数据模型
├── utils/                  # 工具函数
│   ├── auth.py             # JWT 工具函数
│   ├── lunar_date.py       # 公历→农历（MIT，零外部依赖，含万年历数据表）
│   └── ...
├── static/                 # 前端静态资源
│   ├── css/
│   └── js/
│       └── auth.js         # 前端认证库（JWT/cookie/TOTP 处理）
├── templates/              # Jinja2 模板
│   ├── index.html          # 首页
│   ├── login.html          # 登录页（本地 + TOTP）
│   ├── dashboard.html      # 控制台
│   ├── settings.html       # 用户设置
│   ├── agent_chat.html     # 对话页面
│   ├── agent_settings_main.html  # Agent 设置
│   └── agent_files.html    # 文件管理
├── app/                    # 静态挂载目录
│   └── public/filemanager/ # 文件管理器页面（/filemanager）
├── scripts/                # 运维/工具脚本
├── deploy/                 # 部署配置
│   └── helper/             # setuid C helper（bwrap 沙箱网络隔离）
├── docs/                   # 技术文档（部署指南等）
└── history/                 # 历史开发文档（本地保留，不推送）
```

---

## 许可

MIT © 2026 FirstEntrance / lizidaren
