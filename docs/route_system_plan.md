# LLM as a Backend — 路由系统实现计划

## 背景与设计历程

### v0 痛点（2026-05-25 之前）
Agent 在对话中直接写 HTML 给前端渲染。问题：质量不稳定、安全风险、Agent 花时间排版而非思考。

### v1 模板系统（2026-05-31 中午）
提出让 Agent 输出 JSON → 平台预定义模板渲染。

```
Agent 输出 JSON → ChatEvent(type=template_render) → 前端模板渲染
```

关键问题：Agent 需要主动调用 `use_template` 工具，渲染逻辑耦合在 Agent 行为中。

### v2 路由 + SubAgent（2026-06-01 晚）
你提出分层架构：

```
用户输入 → 主 Agent 路由识别 → spawn_subagent → JSON → 模板渲染
```

路由信息、提示词、权限用 VFS JSON 管理。Agent 调用 `route_register` / `route_unregister` 工具。

### v3 独立 API 端点（2026-06-02 上午）
两点关键改进：

1. **SubAgent 直接处理 API 请求，不经主 Agent**：前端调 API 端点 → 后端读路由 JSON → 创建隔离 SubAgent → 返回 JSON。防止污染主会话上下文。

2. **路由定义参考 FastAPI/Flask**：path, methods, parameter validation, schema, middleware（鉴权、限流、bash 脚本可执行）。

---

## 当前设计

### 目录结构

```
/workspace/
  └── routes/
      ├── vocabulary.json    ← Agent 注册的路由
      ├── math.json
      └── ...
```

每个 Agent 有自己独立的路由集。子域名自动决定读哪个 workspace。

### 路由 JSON 定义

```json
{
  "route_id": "vocabulary",
  "version": "1.0",
  "description": "英语词汇查询与解析",
  
  "endpoint": {
    "path": "/routes/vocabulary",
    "methods": ["GET", "POST"],
    "parameters": [
      {
        "name": "query",
        "in": ["query", "body"],
        "type": "string",
        "required": true,
        "description": "要查询的单词或词组"
      }
    ]
  },

  "match": {
    "keywords": ["单词", "词汇", "vocabulary"],
    "min_confidence": 0.5
  },

  "subagent": {
    "model": "qwen3.6-35b-a3b",
    "system_prompt": "你是一个英语词汇助手…",
    "tools": ["web_search"],
    "tool_filter": {"allow": ["web_search"]},
    "max_turns": 3,
    "timeout": 30
  },

  "response": {
    "format": "template",
    "template_id": "vocabulary_card",
    "schema": {
      "type": "object",
      "properties": {
        "word": {"type": "string", "required": true},
        "definitions": {"type": "array", "items": {"type": "object"}}
      }
    },
    "fallback": {"type": "text", "template": "{{.word}}: {{.definition}}"}
  },

  "middleware": [
    {
      "type": "auth",
      "config": {
        "required": true,
        "method": "bash",
        "code": "echo $AUTH_HEADER | jq -r '.user_id'"
      }
    },
    {
      "type": "rate_limit",
      "config": {"requests": 60, "window": 60}
    }
  ]
}
```

### 请求流

```
前端:  GET https://5656.app.firstentrance.net/api/routes/vocabulary?q=aberration
  ↓
反向代理 → agent_hash=5656 → backend
  ↓
API 路由器 /api/routes/{route_id}:
  1. 读 /workspace/routes/{route_id}.json
  2. 参数校验（匹配 schema）
  3. 执行中间件（auth → bash 脚本, rate_limit → 限流）
  4. 创建隔离 SubAgent（新人设，新会话，tool_filter 限制工具）
  5. SubAgent 处理请求 → 返回 JSON
  ↓
前端收到 JSON → 按 template_id 选择模板渲染
  ↓
（不进主 Agent 的聊天对话，不污染上下文）
```

### 与现有系统的衔接

| 现有机制 | 在此方案中的角色 |
|:---------|:----------------|
| `spawn_subagent` | 路由 SubAgent 的创建方式 |
| `tool_filter` | 路由 SubAgent 的工具权限（昨天刚完工） |
| Agent 子域名 | 识别请求属于哪个 Agent 的 route |
| VFS /workspace/ | 路由 JSON 的存储位置 |
| 前端模板渲染 | 前端根据 template_id 选模板渲染 JSON |

---

## 实现步骤

### Step 1: 路由管理工具

**文件**: `services/tools/route_tools.py`

两个工具给主 Agent 管理路由：

- `route_register(route_id, config_json)` — 写入 `/workspace/routes/{route_id}.json`
- `route_unregister(route_id)` — 删除路由文件

### Step 2: API 路由网关

**文件**: `routers/route_gateway.py`

```python
@router.get("/routes/{route_id}")
async def handle_route_get(route_id: str, query=Query(...), agent_hash: str = Depends(get_agent_hash)):
    config = load_route_config(agent_hash, route_id)
    await run_middleware(config["middleware"])
    result = await run_subagent(config["subagent"], task=query)
    return {"route": route_id, "data": result}

@router.post("/routes/{route_id}")
async def handle_route_post(route_id: str, body: dict, agent_hash=Depends(get_agent_hash)):
    # 类似 GET，但参数从 body 读取
```

核心函数 `run_subagent()`: 用 `spawn_subagent` 创建隔离 SubAgent。

### Step 3: 第一个 POC

```
路由: vocabulary
SubAgent: 查词典 + 返回 JSON
模板: vocabulary_card（前端）
测试: curl /api/routes/vocabulary?q=aberration
```

### Step 4: 主 Agent 系统 prompt 更新

在 system_prompt 中注入可用路由列表：

```
你可以在 /workspace/routes/ 注册自定义 API 路由。
用 route_register 注册，用 route_unregister 注销。
注册后用户可直接访问 https://{agent_hash}.app.firstentrance.net/api/routes/{route_id}
```

---

## 不变的部分

- 主 Agent 对话流转发的逻辑不变
- 微信通道保持现有消息模式
- 后端现有的 API 版本前缀可一起升级（v0.2 → v1）
