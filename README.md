# FeClaw — 开源 AI Agent 网关

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](pyproject.toml)

FeClaw 是一个面向个人/小团队的 AI Agent 服务网关。它不是又一个对话 UI——它是一个**消息路由 + 工具编排 + 多 Agent 管理**的轻量后端，专注于让 AI 真正帮你干活，而不是陪你聊天。

```
                   ┌──────────────┐
  Web / 飞书 / 微信 ──→  SmartRouter  ──→  主模型 (DeepSeek/GLM/Claude)
                   │              │            │
                   │  记忆提取 ⤴   │            ├─ 联网搜索
                   │  工具编排 ⤵   │            ├─ 知识库 RAG
                   └──────────────┘            ├─ 文件系统
                                               └─ 自定义 Pipeline
```

## 为什么要用 FeClaw？

| 场景 | 问题 | FeClaw 怎么做 |
|------|------|---------------|
| **错题整理** | 拍张试卷让 AI 批改？AI 经常编造答案 | VLM 提取手写内容 → DeepSeek 结构化 → 比对标准答案 → **准确定位错题** |
| **持续记忆** | 每次对话 AI 都忘了你是谁 | 每日记忆自动提炼 → 结构化长期记忆 → 跨会话保持上下文 |
| **节省 token** | 每次对话都上最强模型 | SmartRouter 先用小模型分析 → 简单任务直接回 → 复杂任务才调大模型 |
| **多 Agent** | 学习助手和编程助手混在一起 | 每个 Agent 独立 prompt + 工具权限 + 记忆，互不干扰 |
| **权限分享** | 想分享 Agent 给朋友，又不想给账号密码 | **TOTP 一次性验证码** — 6 位码，5 分钟有效，扫 Authenticator 就可登录 |

## 快速开始

```bash
# 1. 克隆
git clone https://github.com/lizidaren/FeClaw.git
cd FeClaw

# 2. 安装依赖
pip install -r requirements.txt

# 3. 配置
cp .env.example .env
# 编辑 .env，至少填入 JWT_SECRET 和一个 LLM API Key

# 4. 启动
python3 -m uvicorn main:app --host 0.0.0.0 --port 8080
```

打开 http://localhost:8080 → 注册账号 → 创建你的第一个 Agent。

### Docker（可选）

```bash
docker build -t feclaw .
docker run -p 8080:8080 -v $(pwd)/.env:/app/.env feclaw
```

## 核心功能

### 🧠 SmartRouter — 消息路由

每一条消息首先进入路由层，小模型（如 GLM Flash / DeepSeek-V4）在 **1-2 秒**内判断：

- 普通闲聊 → 直接回，不调大模型
- 需要专业知识 → 走 RAG 知识库
- 需要最新信息 → 调联网搜索
- 需要执行动作 → 分配工具 Pipeline
- 需要深度推理 → 转发大模型（K2.5 / Claude）

### 💾 持续记忆系统

```
用户消息 → 每日日志 (memory/YYYY-MM-DD.md)
               ↓ (定期提炼)
          长期记忆 (MEMORY.md)
               ↓ (会话前加载)
          Agent 可访问的上下文
```

Agent 会记住你的偏好、工作风格、历史决策，不会每次对话都从零开始。

### 🔑 TOTP Agent 分享

不需要分享平台账号密码。Agent 主人生成 6 位验证码：

```
生成分享链接 → {hash}.feclaw.example.com/login?totp=123456
                       ↓
对方输入验证码 → 取得 Agent 操作权限（30 秒滚动、5 分钟有效）
```

支持扫码 Authenticator 绑定，之后可随时生成验证码登录。

### 🌐 双搜索系统

- **轻量搜索**：腾讯搜搜 API，~1 秒返回，适合实时查询
- **深度搜索**：Kimi / 多引擎聚合，~3-5 秒，适合研究型问题

### 🔧 工具编排

Agent 可以通过 Pipeline 编排多个工具：

```
用户提问 → VLM 分析图片 → LLM 格式化 → 智能路由 → 生成回复
                                          ├─ 联网搜索
                                          ├─ 文件系统操作
                                          ├─ 代码执行（沙箱）
                                          └─ 自定义 API 调用
```

## 架构

```
┌──────────┐   ┌──────────┐   ┌───────────┐
│   Web    │   │   飞书    │   │   微信    │  ← 消息通道
└────┬─────┘   └────┬─────┘   └─────┬─────┘
     └───────────────┼───────────────┘
                     ▼
             ┌───────────────┐
             │  SmartRouter  │  ← 大小模型混排，判断意图/路由
             └───────┬───────┘
                     │
         ┌───────────┼───────────┐
         ▼           ▼           ▼
   ┌────────┐  ┌────────┐  ┌────────┐
   │ 主模型  │  │  搜索   │  │ Pipeline│  ← 并行/串行执行
   └────────┘  └────────┘  └────┬───┘
                                │
                    ┌───────────┼───────────┐
                    ▼           ▼           ▼
               ┌────────┐ ┌────────┐ ┌──────────┐
               │ 内存系统 │ │  RAG   │ │ 文件系统  │
               └────────┘ └────────┘ └──────────┘
```

### 目录结构

```
FeClaw/
├── main.py              # 入口 + 路由注册
├── config.py            # 配置定义（Pydantic Settings）
├── .env.example         # 配置模板
│
├── routers/             # HTTP 路由
│   ├── feclaw_domain.py # 核心路由（聊天、设置、Agent 管理）
│   ├── oauth.py         # OAuth/OIDC 认证
│   ├── user.py          # 用户注册/登录/修改密码
│   └── apps_gateway.py  # App 系统网关
│
├── services/            # 核心服务
│   ├── chat_service.py      # 对话引擎
│   ├── smart_router.py      # 智能路由
│   ├── totp_service.py      # TOTP 认证
│   ├── oauth_service.py     # OAuth 客户端
│   ├── agent_init_service.py# Agent 创建/初始化
│   ├── web_channel_service.py
│   ├── pipeline/            # Pipeline 编排
│   │   ├── tools/           # 工具定义
│   │   └── presets/         # 预设 Pipeline
│   └── ...
│
├── models/              # SQLAlchemy 数据模型
├── utils/               # 工具函数
│   ├── auth.py          # JWT 签发/验证
│   └── lunar_date.py    # 公历→农历（MIT，零依赖）
│
├── static/              # 前端静态资源
│   ├── css/
│   ├── js/
│   │   └── auth.js      # 前端认证库
│   └── ...
│
├── templates/           # Jinja2 模板
├── scripts/             # 运维脚本
├── deploy/              # 部署配置
│   ├── helper/          # setuid 沙箱 helper
│   └── ...
└── docs/                # 文档
```

## 配置

所有配置通过 `.env` 文件或环境变量控制。详见 [.env.example](.env.example)。

### 必填项

| 变量 | 说明 |
|------|------|
| `JWT_SECRET` | JWT 签名密钥，任意长随机字符串 |
| 至少一个 LLM API Key | 见下方模型配置 |

### 模型配置

FeClaw 兼容任何 OpenAI/Anthropic 协议的 API 提供商：

```ini
# 直接配置
LLM_API_KEY=sk-your-key
LLM_API_BASE=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat

# 或通过环境变量（推荐）
DEEPSEEK_API_KEY=sk-xxx
ZHIPU_API_KEY=xxx
OPENAI_API_KEY=sk-xxx
```

### 存储

```ini
# 本地文件存储（默认）
VFS_BACKEND=local

# 腾讯云 COS
VFS_BACKEND=cos
TENCENT_COS_SECRET_ID=xxx
TENCENT_COS_SECRET_KEY=xxx
TENCENT_COS_REGION=ap-guangzhou
TENCENT_COS_BUCKET=feclaw-data
```

## 认证方式

### 本地认证（开箱即用）

访问 `/login` → 注册 → 登录。无需外部依赖。

### OAuth / OIDC SSO（可选）

兼容任何 OIDC Provider（Keycloak、Authentik、Authelia 等）：

```ini
OAUTH_CLIENT_ID=feclaw
OAUTH_CLIENT_SECRET=your-secret
OAUTH_REDIRECT_URI=https://feclaw.example.com/api/oauth/callback
OAUTH_PROVIDER_URL=https://idp.example.com
```

端点默认从 `OAUTH_PROVIDER_URL` 推导，也支持逐项覆盖：

```ini
OAUTH_AUTHORIZE_URL=https://idp.example.com/custom/authorize
OAUTH_TOKEN_URL=https://idp.example.com/custom/token
OAUTH_USERINFO_URL=https://idp.example.com/custom/userinfo
OAUTH_JWKS_URL=https://idp.example.com/custom/jwks
```

## 技术栈

| 层 | 技术 |
|---|---|
| **后端** | Python 3.12+, FastAPI |
| **数据库** | SQLite（开发）/ MySQL（生产），SQLAlchemy |
| **消息通道** | Web UI / 飞书机器人 / 微信 iLink |
| **对象存储** | 腾讯云 COS / 本地文件系统 |
| **模型调用** | OpenAI / Anthropic 兼容 API |
| **前端** | Jinja2 模板 + 手写 CSS (Glassmorphism) |
| **沙箱** | bwrap + seccomp BPF（代码执行隔离） |
| **认证** | 本地 JWT + OAuth/OIDC SSO + TOTP |

## 许可

MIT © 2026 FirstEntrance / lizidaren
