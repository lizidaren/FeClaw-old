# FeClaw Session Memory Service 审计

审计日期：2026-05-30

## 审计范围

- `services/session_memory_service.py` — 核心提取引擎
- `services/session_memory_tools.py` — 受限工具定义与执行器
- `services/chat_service.py` — 主要消费方（API 通道）
- `services/feclaw_chat_service.py` — 次要消费方（Web/微信通道）
- `services/virtual_filesystem.py` — VFS 底层（cat/echo）
- `config.py` — 配置项 `SESSION_MEMORY_ENABLED`

## 关键发现

### CRITICAL: session_memory.md 提取后从未被 Agent 消费
`build_system_prompt()` 读取 soul.md, identity.md, user.md, memory.md，但**不读取 session_memory.md**。整个提取管道缺少消费环节。

### HIGH: 并发写入竞态
多个后台任务可同时覆写 session_memory.md，无互斥机制。VFS echo 非原子操作。

### HIGH: extract() 中 tool_calls 循环内消息重复追加
当 LLM 一次返回多个 tool_calls 时，assistant 消息在循环内被重复添加，损坏多轮 LLM 对话历史。

### MEDIUM: 多处边界处理问题
- 提取失败后状态未重置，导致反复重试
- 历史裁剪使 last_extract_idx 失效
- Web 通道状态追踪不完整
- 初始化检查依赖脆弱的中文字符串匹配
- 仅取最近 10 条消息给 LLM，可能丢失上下文

## 输出文件

- `AUDIT_REPORT.md` — 完整审计报告
- `FIX_SUGGESTIONS.md` — 具体代码补丁建议
