# FeClaw 需求描述

> 项目定位：智能体网关平台（Agent Gateway）

---

## 项目概述

FeClaw 是 FirstEntrance 系列的智能体网关平台，负责 Agent 的创建、管理、配置和运行。用户可以创建自己的 AI 助手，配置 persona、style 和虚拟文件系统（VFS），并通过多种渠道（Web、微信）与 Agent 交互。

---

## 功能需求

### 1. Agent 管理

| 功能 | 描述 | 状态 |
|------|------|------|
| Agent 创建 | 创建新的 Agent 实例 | ✅ |
| Agent 列表 | 查看用户的所有 Agent | ✅ |
| Agent 配置 | 配置 persona、style、VFS | ⏳ 待完善 |
| Agent 删除 | 删除 Agent 实例 | ⏳ 待完善 |
| Agent 初始化界面 | persona/style/VFS 配置界面 | ⏳ 待完善 |

### 2. Agent 访问

| 功能 | 描述 | 状态 |
|------|------|------|
| Agent 控制台 | Dashboard 管理界面 | ✅ |
| Agent 专属页 | `{hash}.feclaw.chat` 专属域名 | ✅ |
| TOTP 直达 | 通过 TOTP 直接访问单个 Agent | ✅ |
| OAuth 登录 | 通过 Platform 登录控制台 | ✅ |

### 3. 聊天服务

| 功能 | 描述 | 状态 |
|------|------|------|
| Web 聊天 | 通过 Web 界面与 Agent 聊天 | ✅ |
| 微信接入 | 通过微信公众号/小程序与 Agent 聊天 | ✅ |
| 流式响应 | SSE 流式输出 | ✅ |
| 历史消息 | 消息历史存储和检索 | ✅ |
| 消息压缩 | 历史消息自动压缩 | ✅ |

### 4. 虚拟文件系统（VFS）

| 功能 | 描述 | 状态 |
|------|------|------|
| 文件存储 | 腾讯云 COS 存储 | ✅ |
| 目录操作 | ls, cd, mkdir, rm 等 | ✅ |
| 文件操作 | cat, echo, cp, mv 等 | ✅ |
| 图片去重 | SHA256 hash + 大小去重 | ✅ |
| 公共空间 | `/public/` 只读共享空间 | ✅ |
| Agent 隔离 | 每个 Agent 独立 VFS | ⏳ 待完善 |

### 5. Agent 工具

| 功能 | 描述 | 状态 |
|------|------|------|
| spawn_subagent | 创建子 Agent 执行任务 | ✅ |
| 网络搜索 | Kimi/Brave 搜索 | ✅ |
| 网络获取 | web_fetch 获取网页内容 | ✅ |
| Bash 命令 | VFS 内执行 bash 命令 | ✅ |
| 多媒体处理 | 图片、视频处理 | ✅ |

### 6. 多渠道接入

| 功能 | 描述 | 状态 |
|------|------|------|
| Web 渠道 | HTTP API + SSE | ✅ |
| 微信渠道 | iLink 协议对接 | ✅ |
| 飞书渠道 | ⏳ 待开发 | - |

### 7. 静态网站托管

| 功能 | 描述 | 状态 |
|------|------|------|
| Landing Page | `feclaw.chat` 根域名介绍页 | ✅ |
| Agent 专属页 | `{hash}.feclaw.chat` | ✅ |
| 用户自定义页面 | 用户上传静态网站 | ✅ |

---

## 技术栈

- **后端**: Python FastAPI
- **数据库**: SQLite（临时）→ MySQL（正式）
- **存储**: 腾讯云 COS
- **认证**: OAuth Client + JWT
- **LLM**: 多模型支持（MiniMax、Kimi、DeepSeek 等）

---

## 从 FirstEntranceAPP 迁移的核心文件

### Routers

| 文件 | 大小 | 描述 |
|------|------|------|
| `feclaw_domain.py` | 75KB | Agent 域名路由 |
| `feclaw_chat.py` | 6KB | 聊天 API |
| `feclaw_chat_ui.py` | 35KB | 聊天界面 |
| `static_site.py` | 11KB | 静态网站托管 |
| `workspace.py` | 24KB | 工作空间管理 |
| `wechat.py` | 65KB | 微信接入 |

### Services

| 文件 | 大小 | 描述 |
|------|------|------|
| `agent_service.py` | 26KB | Agent 管理核心 |
| `agent_tools_service.py` | 93KB | Agent 工具核心 |
| `feclaw_chat_service.py` | 11KB | 聊天服务 |
| `virtual_filesystem.py` | 103KB | VFS 核心 |
| `storage_service.py` | 17KB | COS 存储服务 |
| `wechat_service.py` | 70KB | 微信服务 |
| `totp_service.py` | 6KB | TOTP 直达 |

---

## API 端点

### OAuth Client

| 端点 | 方法 | 描述 |
|------|------|------|
| `/api/oauth/login` | GET | 发起 OAuth 登录 |
| `/api/oauth/callback` | GET | OAuth 回调处理 |

### Agent 控制台

| 端点 | 方法 | 描述 |
|------|------|------|
| `/api/console/agents` | GET | 获取 Agent 列表 |
| `/api/console/agents/{hash}` | GET | 获取 Agent 详情 |
| `/api/console/agents` | POST | 创建新 Agent |
| `/api/console/agents/{hash}` | DELETE | 删除 Agent |

### 聊天

| 端点 | 方法 | 描述 |
|------|------|------|
| `/api/chat/{agent_hash}` | POST | 发送消息 |
| `/api/chat/{agent_hash}/stream` | POST | 流式消息 |

---

## 数据库模型

### AgentProfile 表

| 字段 | 类型 | 描述 |
|------|------|------|
| id | Integer | 主键 |
| agent_hash | String(4) | Agent 唯一标识（索引） |
| user_id | String | 所属用户 |
| name | String | Agent 名称 |
| persona | Text | Agent persona 配置 |
| style | Text | Agent style 配置 |
| is_default | Boolean | 是否为默认 Agent |
| created_at | DateTime | 创建时间 |
| updated_at | DateTime | 更新时间 |

---

## 默认 Agent

- **ID**: 5178
- **Hash**: 默认生成
- **TOTP Secret**: `CXA3WJ7OL5OVVNKCC2O4JHUTPH3ZWQHX`
- **用途**: 内测阶段默认可用

---

## 部署信息

- **域名**: `feclaw.chat`
- **端口**: 8082
- **服务器路径**: `/root/Projects/FeClaw`

---

## 相关文档

- [架构重构（2026-04-26）](/home/lch/.openclaw/workspace/MEMORY.md#架构重构2026-04-26)
- [VFS 文件系统](/home/lch/.openclaw/workspace/MEMORY.md#虚拟文件系统-vfs2026-04-05-重构)
- [微信接入](/home/lch/.openclaw/workspace/MEMORY.md#wechat-oauth-对接2026-04-19)