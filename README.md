# FeClaw — 你的 AI 学习搭档

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](pyproject.toml)

> **让 AI 的浪潮，惠及每一个学生。**  
> K12 学习场景优化，目前主要针对高考。

FeClaw 不是又一个通用 AI 对话——它是专为学习场景设计的 AI 助手，持续记忆你的学习进度，帮你整理错题，查资料不编造。

## 核心特色

### 🧠 可持续记忆

每次对话记录关键信息，每日自动提炼到长期记忆。下次回来，AI 还记得你上次的进度。不是堆历史消息，而是不断浓缩。

### 🌐 双搜索系统

查教材走内置知识库，查时事走多源联网搜索。自动路由，你只管问。

### 设计哲学

**All in Text** — 所有数据进入主模型前先文本化。查找处理都更高效。

**大小模型分步混排** — 深度模型负责复杂推理，轻量模型处理简单任务。各司其职，复杂场景不降质，日常对话少等待。

## 跟普通 AI 有什么不一样？

| | FeClaw | 普通 AI |
|---|---|---|
| 核心架构 | All in Text + 大小模型混排 | 单一模型 |
| 搜索 | 知识库 + 多源联网，自动路由 | 需要用户手动开启联网 |
| 记忆 | 每日提炼，持续累积 | 对话结束就忘记 |
| 错题 | 自动识别并整理 | 无专项支持 |

### 试试这些

- 「帮我整理今天的数学错题」
- 「这道物理题怎么解？」
- 「整理一下最近学过的化学知识点」

## 技术栈

| 层 | 技术 |
|---|---|
| 后端 | Python 3.12+, FastAPI |
| 数据库 | SQLite（开发）/ MySQL（生产），SQLAlchemy |
| 消息通道 | Web / 飞书 / 微信 |
| 对象存储 | 腾讯云 COS / 本地文件系统 |
| 模型调用 | OpenAI / Anthropic 兼容 API（接入各厂商大模型） |
| 前端 | Jinja2 模板 + 手写 CSS |
| 沙箱 | bwrap + seccomp BPF（代码执行隔离） |
| 认证 | 本地 JWT + OAuth/OIDC SSO + TOTP |

## 快速开始

```bash
# 依赖
pip install -r requirements.txt

# 配置
cp .env.example .env
# 编辑 .env 填入 JWT_SECRET 和 LLM API Key

# 启动
python3 -m uvicorn main:app --host 0.0.0.0 --port 8080
```

打开 http://localhost:8080 注册账号即可使用。

## 配置

所有配置通过 `.env` 文件。详见 [.env.example](.env.example)。

### 必填

| 变量 | 说明 |
|------|------|
| `JWT_SECRET` | JWT 签名密钥，任意长随机字符串 |
| 至少一个 LLM API Key | 见下方模型配置 |

### 模型配置

兼容任何 OpenAI / Anthropic 协议的 API：

```ini
# 直接配置
LLM_API_KEY=sk-your-key
LLM_API_BASE=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat

# 或通过环境变量
DEEPSEEK_API_KEY=sk-xxx
ZHIPU_API_KEY=xxx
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

兼容 Keycloak、Authentik、Authelia 等 Provider。在 `.env` 中配置：

```ini
OAUTH_CLIENT_ID=feclaw
OAUTH_CLIENT_SECRET=your-secret
OAUTH_REDIRECT_URI=https://feclaw.example.com/api/oauth/callback
OAUTH_PROVIDER_URL=https://idp.example.com
```

### TOTP Agent 分享

不分享平台账号密码，生成 6 位一次性验证码即可分享 Agent 访问权限（30 秒滚动、5 分钟有效窗口）。

## 目录结构

```
FeClaw/
├── main.py              # 入口
├── config.py            # 配置定义
├── .env.example         # 配置模板
├── routers/             # HTTP 路由
│   ├── feclaw_domain.py # 核心路由（聊天、Agent 管理）
│   ├── oauth.py         # OAuth/OIDC 认证
│   ├── user.py          # 用户注册/登录/修改密码
│   └── apps_gateway.py  # App 系统
├── services/            # 核心服务
│   ├── chat_service.py      # 对话引擎
│   ├── smart_router.py      # 智能路由
│   ├── web_channel_service.py
│   ├── pipeline/            # 工具编排
│   │   └── tools/
│   └── ...
├── models/              # 数据模型
├── utils/               # 工具函数
├── static/              # 前端资源
├── templates/           # 页面模板
├── scripts/             # 运维脚本
└── deploy/              # 部署配置
```

## 许可

MIT © 2026 FirstEntrance / lizidaren
