# FeClaw 提示词审计 - 项目上下文

## 项目概要

FeClaw 是 FirstEntrance 的智能体网关平台（FastAPI），为 AI 辅助学习提供 Agent 管理、工具调用、会话管理等功能。

## 提示词拼接链路

```
用户请求 → FeClawChatService.chat_stream()
  ├── 图片预处理 (3D/4D VL 描述 → 注入用户消息)
  └── ChatService.chat()
        ├── build_system_prompt()
        │     ├── 时间头部 (BJT + 农历)
        │     ├── AgentProfile.system_prompt (DB 优先级)
        │     └── VFS 文件拼接:
        │           ├── soul.md → 【人格设定】
        │           ├── identity.md → 【身份配置】
        │           ├── user.md → 【用户信息】
        │           ├── memory.md → 【长期记忆】
        │           ├── index.md → 【平台信息】
        │           ├── principles.md → 【工具调用原则】
        │           ├── session_management.md → 【会话管理】
        │           ├── image_processing.md → 【图片处理】
        │           ├── skills/INDEX.md → 【技能系统】
        │           ├── RAG 向量结果 → 【知识库参考】
        │           └── BOOTSTRAP.md → 【初始化引导】
        ├── _build_messages() → [system, ...history, user]
        └── AgentExecutor.chat_with_tools()
              ├── SmartRouter.route() (小模型预决策)
              │     └── SR_PROMPT + persona + context
              ├── _get_tool_definitions() (32 工具 schema)
              ├── 注入 SR 规则 / 预取数据 / 向量搜索
              └── LLM 调用循环 (最多 50 轮)
```

## 关键发现

1. **BOOTSTRAP.md 永不删除**: 初始化完成后可能残留，每次 800+ tokens
2. **memory.md 反馈循环**: 压缩→追加→加载→更易压缩
3. **32 工具全量发送**: ~3000 tokens 固定开销
4. **系统提示词无条件拼接**: 8-12 section 始终加载
5. **工具描述大量重复**: 参数在 @tool 和 docstring 双写

## 核心文件路径

| 文件 | 职责 |
|------|------|
| `services/chat_service.py` | 系统提示词构建 |
| `services/agent_executor.py` | 工具调用循环 |
| `services/smart_router.py` | 路由决策 |
| `services/feclaw_chat_service.py` | 图片预处理 |
| `services/message_compactor.py` | 上下文压缩 |
| `services/tools/*.py` | 32 个工具定义 |
