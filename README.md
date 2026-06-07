# FeClaw — 开源 AI Agent 网关

FeClaw 是一个面向个人/小团队的 AI Agent 服务网关。它不是一个对话 UI，而是一个**消息路由 + 工具编排 + 代理管理**的轻量后端。

## 核心思路

### All in Text

一切以文本模态为中心。不要图片识别、不要语音合成——纯文本交互，体量小、速度快、模型成本低。混合使用大小模型：

- **大模型**（Claude / GPT / Kimi 等）：负责理解意图、规划步骤、生成回复
- **小模型**（GLM Flash / DeepSeek 等）：负责格式化、分类、路由判断等简单任务
- **内联 prompt**：不需要每次对话都调 LLM 的简单规则，直接写在代码里

### 消息路由（SmartRouter）

每一条消息首先进入路由层，判断应该怎么处理：

- 普通对话 → 直接走主模型
- 需要知识库 → 走 RAG 检索
- 需要联网 → 走 web search
- 需要工具 → 执行对应 pipeline

### 多 Agent + 持续记忆

- 每个 Agent 独立的 system prompt + 工具权限
- 记忆系统：`MEMORY.md` + 每日日志 → 定期提炼 → 长期记忆
- 跨会话上下文保持

## 技术栈

| 层 | 技术 |
|---|---|
| Web 框架 | FastAPI (Python 3.12+) |
| 数据库 | SQLite (better-sqlite3 / SQLAlchemy) |
| 消息通道 | Feishu / WeChat / 自托管 Web |
| 对象存储 | 腾讯云 COS |
| 模型调用 | OpenAI / Anthropic 兼容接口 |
| 沙箱 | bwrap + seccomp BPF |

## 快速开始

```bash
# 依赖
pip install -r requirements.txt

# 配置
cp .env.example .env
# 编辑 .env 填入 API Key 等配置

# 启动
python3 -m uvicorn main:app --host 0.0.0.0 --port 8080
```

打开 http://localhost:8080 即可使用。

## 认证方式

### 本地认证（默认，开箱即用）

FeClaw 内置用户系统：注册 → 登录 → JWT，无需外部依赖。
访问 `/login` 创建账号即可。

### OAuth / OIDC SSO（可选）

如需单点登录，在 `.env` 中配置 OAuth 项，支持任意兼容 OIDC 的 Provider
（Keycloak、Authelia、Authentik、FirstEntrancePlatform 等）：

```ini
OAUTH_CLIENT_ID=feclaw
OAUTH_CLIENT_SECRET=your-secret
OAUTH_REDIRECT_URI=https://feclaw.example.com/api/oauth/callback
```

端点默认从 `OAUTH_PROVIDER_URL` 推导 OIDC 标准路径
（`/authorize`、`/token`、`/userinfo`、`/.well-known/jwks.json`）。
如 Provider 使用非标准路径，可逐项覆盖：

```ini
OAUTH_AUTHORIZE_URL=https://idp.example.com/oauth/authorize
OAUTH_TOKEN_URL=https://idp.example.com/oauth/token
OAUTH_USERINFO_URL=https://idp.example.com/oauth/userinfo
OAUTH_JWKS_URL=https://idp.example.com/.well-known/jwks.json
```

## 目录结构

```
FeClaw/
├── main.py              # 入口 + 路由注册
├── config.py            # 配置读取
├── requirements.txt
├── models/              # 数据库模型
├── routers/             # HTTP 路由
├── services/            # 核心服务
│   ├── chat_service.py
│   ├── smart_router.py
│   ├── web_channel_service.py
│   ├── vfs_fuse_daemon.py
│   └── ...
├── utils/               # 工具函数
│   └── lunar_date.py    # 公历→农历转换（MIT，零依赖）
├── scripts/             # 工具脚本
├── deploy/              # 部署配置
└── public/              # 静态文件 / 模板
```

## 许可证

MIT © 2026 FirstEntrance / lizidaren
