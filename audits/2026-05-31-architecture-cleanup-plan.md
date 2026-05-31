# 架构清理计划 (architecture_cleanup_plan.md) — 审计报告

审计日期：2026-05-31

## 范围

对 `FeClaw/docs/architecture_cleanup_plan.md` v1 方案的批判性审查，验证其假设的准确性，并识别如果按此执行可能出现的隐蔽问题。

审计方式：逐项阅读方案中的每一条改动，与代码库实际状况交叉验证。

---

## 方案假设验证

### 已验证正确的假设

| 方案声称 | 实际代码 |
|---------|---------|
| AgentService 只有 3 处实例化 | ✅ 确认：`chat_service.py:116`, `scheduler_service.py:339`, `scheduler_service.py:789` |
| SchedulerService 的 `AgentService(user_id)` 参数错误 | ✅ 确认：user_id 被当作 agent_hash 传入 |
| ChatHistory 模型有 `channel` 列 | ✅ 确认：`models/database.py:354` 已定义 `Column(String(16))` |
| ScheduledTask 有 `agent_hash` 和 `channel` 字段 | ✅ 确认：`agent_hash` String(16) default=""，`channel` String(32) nullable |
| WeChat 去重在 WeChatMessage.msg_id 上 | ✅ 确认：`wechat_service.py:981-988` |
| end_conversation DELETE 所有 WeChatMessage | ✅ 确认：`session_tools.py:204-207` |

### 不准确或遗漏的假设

| 方案声称 | 实际状况 | 影响 |
|---------|---------|------|
| ChatHistory.channel "未迁移到 DB" | channel 列在模型中已定义，但 `_save_conversation()` 从不设置它 → 所有现有行的 channel 为 NULL | 不是缺 DDL，是代码不写值；需要修复 `_save_conversation()` |
| "全局搜索 AgentService"即可找到所有引用 | **遗漏了 `services/message_compactor.py:669`**，该处调用 `agent.chat_with_tools(internal_messages)` | 删除 AgentService 时会漏掉这个引用，导致压缩功能崩溃 **(见 CRITICAL #1)** |
| AgentService 是"纯透传层" | `agent_service.py` 中还有 `_parse_and_execute_tools` 死代码（AUDIT_REPORT.md 已记录），以及 `chat()` 方法有独立的压缩逻辑 | 所谓的"纯透传"并不完全准确，`chat()` 有独立的 token 检查和压缩逻辑 |

---

## CRITICAL

### 1. message_compactor.py 的 AgentService 引用未被方案提及

**位置**: `services/message_compactor.py:669`

```python
async for chunk in agent.chat_with_tools(internal_messages):
```

这是 `MessageCompactor` 内部的方法，用于在压缩过程中让 Agent 执行工具调用（如总结后写入 memory 文件）。方案全文搜索 `AgentService` 后只在风险表中笼统提及"其他文件有未发现的引用"，但没有列出这个具体位置。

如果删除 `AgentService`，需要将此处改为直接使用 `AgentExecutor` 或通过 `ChatService` 调用。但 `MessageCompactor` 调用 `chat_with_tools` 的上下文与正常对话不同——它不使用 ChatService 的完整生命周期（pre_hook、历史加载、会话保存），而是直接在压缩管道中运行带工具的 LLM 调用。

**建议**: 在方案中明确添加 `message_compactor.py:669` 的迁移路径；压缩上下文需要一个轻量的 `AgentExecutor.chat_with_tools()` 调用，不适合走完整 `ChatService.chat()`。

### 2. ChatService._load_history() 无 channel 过滤 → 跨渠道消息泄露

**位置**: `services/chat_service.py:453-468`

```python
records = db.query(ChatHistory).filter(
    ChatHistory.user_id == int(self.user_id),
    ChatHistory.agent_hash == self.agent_hash
).order_by(ChatHistory.created_at.asc()).limit(40).all()
```

当前查询条件是 `user_id + agent_hash`，没有 `channel` 过滤。在现状下这是"安全的"，因为只有 Web 路径在使用 ChatHistory，WeChat 在 WeChatMessage 表。

但方案步骤 B（WeChat 双写到 ChatHistory）之后，同一个 user_id + agent_hash 下会同时存在 `channel="web"` 和 `channel="wechat"` 的记录。Web 的 `_load_history()` 会把微信消息加载到 Web 对话上下文中，反之亦然。

**建议**: 在方案步骤 A（加 meta + channel 列）同时，必须将 `_load_history()` 的查询改为按 channel 过滤：

```python
records = db.query(ChatHistory).filter(
    ChatHistory.user_id == int(self.user_id),
    ChatHistory.agent_hash == self.agent_hash,
    ChatHistory.channel == self.channel   # ← 必须加
).order_by(ChatHistory.created_at.asc()).limit(40).all()
```

### 3. pre_hook JSON 路径查询可能与 SQLite 3.31 不兼容

**位置**: 方案第 107 行

```python
existing = db.query(ChatHistory).filter(
    ChatHistory.meta["wechat_metadata"]["msg_id"].astext == msg_id
).first()
```

SQLAlchemy 的 `.astext` 在 SQLite 上被翻译为 `->>` 操作符。`->>` 是 SQLite 3.38.0（2022-02-22）引入的。Ubuntu 20.04（WSL2 环境）的 SQLite 版本是 3.31.1，**不支持 `->>` 操作符**。

方案附录第 1 项声称"实测 3.31.1 完全支持"，但只测试了 `json_extract()` 函数（等价于 `->`），没有测试 `->>`（.astext）。两者是不同的——`json_extract()` 返回 JSON 类型，`->>` 返回 text 类型。在 SQLAlchemy 中，`.astext` 属性明确使用 `->>`。

**建议**: 在目标环境中实测此查询；或使用 `func.json_extract()` 代替 `.astext`：

```python
from sqlalchemy import func
func.json_extract(ChatHistory.meta, '$.wechat_metadata.msg_id') == msg_id
```

---

## HIGH

### 4. end_conversation 从 DELETE 改为 session_reset_at 的时序竞争

**位置**: 方案第 226-230 行，第 246 行步骤 F

方案提出：end_conversation 不再 DELETE WeChatMessage，改为设置 `session_reset_at`，由 `_load_history()` 用 `WHERE created_at > session_reset_at` 过滤。

**时序竞争场景**：

```
时间线:
T1: 用户发消息 A → 写入 ChatHistory (created_at = T1)
T2: 用户触发 end_conversation → 设置 session_reset_at = T2
T3: 用户发消息 B → 写入 ChatHistory (created_at = T3)
T4: _load_history() → WHERE created_at > session_reset_at (=T2)
    → 返回 A 和 B（因为 A.created_at > session_reset_at
      当 session_reset_at 在 T2 写入，T1 < T2 → A 被正确过滤
```

实际上这个场景是安全的——`_load_history` 用 `>` 过滤，T1 < T2 的消息 A 被排除。但需要确保：

1. `session_reset_at` 用 `datetime.utcnow()` 设置，写入时没有时钟偏移问题
2. ChatHistory 的 `created_at` 也是 `datetime.utcnow()` —— 需要确认 DB 默认值和 Python 代码时间戳一致

当前 WeChatMessage 的 `created_at` 使用 Python `datetime.utcnow()` 设置（`wechat_service.py:_save_message`），而 ChatHistory 也用 Python 设置。在过渡期间，两个表的时间戳来源一致，没有偏移问题。

**真正的隐患**: `end_conversation` 工具执行 DELETE 的同时设置 `session_reset_at`。在过渡期间（步骤 D 双去重），如果 DELETE 成功但 pre_hook 的 ChatHistory 查询先于 `session_reset_at` 写入完成，可能会漏掉重复消息。

**建议**: 在过渡期间，`end_conversation` 先设置 `session_reset_at` 再 DELETE WeChatMessage，确保新消息从 ChatHistory 加载时已过滤。

### 5. ScheduledTask.agent_hash 默认空字符串 → 迁移缺失

**位置**: `models/database.py:210`

```python
agent_hash = Column(String(16), default="")
```

方案步骤 #13 假设可以直接使用 `task.agent_hash` 和 `task.channel`。但 `agent_hash` 默认值为空字符串，且 `channel` 为 nullable。

现存数据库中的定时任务可能：
- `agent_hash = ""`（旧任务，创建时未设置此字段）
- `channel = NULL`（旧任务）

直接使用这些值构造 `ChatService(agent_hash="")` 会失败——没有 hash 为空的 Agent。

**建议**: 在修复 SchedulerService 之前，执行数据迁移：
```sql
UPDATE scheduled_tasks SET agent_hash = (
    SELECT agent_hash FROM wechat_bindings WHERE user_id = scheduled_tasks.user_id LIMIT 1
) WHERE agent_hash = '' OR agent_hash IS NULL;

UPDATE scheduled_tasks SET channel = 'wechat' WHERE channel IS NULL;
```
方案中需要增加此步骤。

### 6. ChatInput/Parser 签名变更影响所有调用方

**位置**: 方案第 321-338 行（第 9 节）

方案提出将 `chat()` 签名从 `chat(user_input, image_url, skip_history)` 改为 `chat(ChatInput)`。这是破坏性 API 变更。

当前调用方：
- `feclaw_chat_service.py` — Web SSE 路径
- `routers/wechat.py` — WeChat 路径
- `scheduler_service.py` — 定时任务（改造后）

三个调用方必须同步修改，无法逐步部署。方案没有提到迁移策略。

**建议**: 分两阶段：
1. 第一阶段：添加 `ChatInput` 参数支持，保留旧签名兼容（deprecation warning）
2. 第二阶段：移除旧签名

或提供 `ChatInput.from_legacy(text, image_url)` 工厂方法，让调用方逐步迁移。

### 7. dual-write 期间无事务保证

**位置**: 方案步骤 B

方案提出"双写：WeChat 消息同时写入 WeChatMessage + ChatHistory"。当前代码中：

- `WeChatMessage` 写入在 `wechat_service.py:_save_message()`（有独立 DB 会话）
- `ChatHistory` 写入在 `chat_service.py:_save_conversation()`（有独立 DB 会话）

这两个写入在不同会话中，没有共享事务。如果 ChatHistory 写入失败而 WeChatMessage 写入成功：
- 去重基于 WeChatMessage.msg_id 找到重复 → 跳过
- 但 ChatHistory 中没有这条消息 → 历史加载丢消息
- 反过来：ChatHistory 写入成功，WeChatMessage 失败 → 去重失效（msg_id 不在 WeChatMessage 表中）

**建议**: 至少保证写入顺序（先 ChatHistory，后 WeChatMessage），并在失败时有日志告警。长期方案是统一到一个事务中。

---

## MEDIUM

### 8. ChatHistory 加 session_id 后，ConversationSession 表成为冗余

**位置**: 方案第 424-441 行（第 12 节）

方案提出在 ChatHistory 加 `session_id` 列，用于过滤会话。但 Web 路径当前使用 `ConversationSession` 表（`feclaw_chat_service.py:441`），其 `messages` 列存储完整对话 JSON。

加 `session_id` 到 ChatHistory 意味着 Web 路径可以从 ChatHistory 直接加载历史（按 `session_id + channel = 'web'` 过滤），不再需要 ConversationSession 的 `messages` JSON 冗余存储。

但方案没有讨论 ConversationSession 的去留问题。最终会形成三个数据源：
- ChatHistory（行级）— 所有渠道
- ConversationSession（JSON blob）— 仅 Web
- WeChatMessage（行级）— 过渡期后退役

ConversationSession 的 `messages` JSON（包含完整的 role/content 数组）和 ChatHistory 的行级存储是重复的。需要明确 ConversationSession 是退役还是仅保留 metadata（summary、topic）。

**建议**: 在方案中明确 ConversationSession 的去向——退役或缩减为 metadata-only。

### 9. 微信消息 10 条限制在 ChatService 统一后丢失

**位置**: `routers/wechat.py:1308-1345`

WeChat 路径有 10 条消息上限 + 缓冲逻辑（因微信 API 限制）。方案步骤 #7 提到"保留 buffer/限流/typing 等 WeChat 特有逻辑在 renderer 层"，但没有具体说明 10 条限制如何处理。

如果 ChatService 统一加载历史（`_load_history()` 默认 limit 40 条），WeChat 路径会加载远超 10 条的消息，破坏 WeChat 的限流机制。

**建议**: ChatService 的 `_load_history()` 需要支持可配置的 `max_messages` 参数，WeChat 渠道传入 10。

### 10. 方案未处理 WeChatService._save_message() 的副作用

**位置**: `services/wechat_service.py:981`

当前 WeChat 去重在 `_save_message()` 内部处理——如果发现重复 msg_id，整个函数提前返回，消息不保存。如果改为 pre_hook 去重（返回 `""` 静默终止），pre_hook 必须在 `_save_message` 之前执行，否则重复消息仍然会被写入 WeChatMessage 表。

方案没有明确说明 pre_hook 在 WeChat 处理流程中的注入位置。

**建议**: 明确 pre_hook 在 WeChat 处理管道中的执行时机——必须在 `_save_message()` 之前。

### 11. end_conversation 迁移后，WeChatMessage 表语义变化

**位置**: 方案步骤 F

当 end_conversation 从硬删除改为 `session_reset_at` 软标记后：
- WeChatMessage 表不再有"新会话"的语义（所有消息都保留）
- 但 `_save_message()` 的去重逻辑（查 msg_id 是否已存在）仍会阻止重发
- 如果用户在同一 agent 下真的想"全新开始"，历史 WeChatMessage 中的 msg_id 会导致重复检测失败，把所有新消息当重复

这是一个边缘情况——微信 msg_id 是全局唯一的，不会在新会话中重复。但需要确认 WeChat 平台的 msg_id 生成机制。

### 12. 方案的 SQLite DDL 顺序问题

**位置**: 方案第 217-218 行，第 434-441 行

方案有两处提出 ALTER TABLE：
1. 第 217 行：`ALTER TABLE chat_history ADD COLUMN channel VARCHAR(16)` — 但模型已有此列
2. 第 436 行：`ALTER TABLE chat_history ADD COLUMN session_id VARCHAR(32)` — 新列

但 SQLite 不支持 `ALTER TABLE ADD COLUMN IF NOT EXISTS` 语法（3.31 版本），重复执行会报错。

**建议**: 迁移脚本需要检查列是否已存在，或使用 try/except 包裹。

---

## LOW

### 13. `_auto_save_current_session()` 写入 ConversationSession 但 WeChat 新架构不再使用

方案步骤 #11 提出删除 resume 功能和 `_auto_save_current_session()`。但 `_auto_save_current_session()` 创建的 `ConversationSession` 记录（使用 `autosave-{uuid}` 前缀的 session_id）在删除后会成为孤儿数据，因为 Web 路径的 ConversationSession 列表会显示这些自动保存的会话。

**建议**: 删除 `_auto_save_current_session` 的同时清理已有的 autosave 会话记录。

### 14. Web → 微信模式（方案第 8 节）的 UX 风险未量化

方案第 8 节提出 Web 默认入口改为单窗口模式（类似微信），不显示会话列表。这是一个重大的 UX 变更：
- 现有 Web 用户期望侧边栏会话切换功能
- 单窗口模式意味着所有对话在一个 timeline 中，无法"切换话题"
- if 用户有多个 Agent，单窗口模式需要切换 Agent 才能切换话题

方案标注为"中远期"是正确的，但需要更详细地评估向后兼容性和用户迁移方案。

### 15. 图片/文件附件方案缺少 VFS 生命周期管理

方案第 9 节提出 Attachment 作为一等数据传入 ChatService，图片保存到 VFS。但没有提到：
- 图片在 VFS 中的生命周期（多久清理？会不会无限增长？）
- 微信图片有 3 天有效期，下载到 VFS 后的过期策略
- COS 存储成本

这些问题在现有代码中同样存在，但方案将附件处理集中到 ChatService 后，积累速度会更快。

---

## 汇总

| # | 问题 | 严重性 |
|---|------|--------|
| 1 | message_compactor.py 的 AgentService 引用未被方案提及 | **CRITICAL** |
| 2 | ChatService._load_history() 无 channel 过滤 → 跨渠道消息泄露 | **CRITICAL** |
| 3 | pre_hook JSON `->>` 操作符与 SQLite 3.31 不兼容 | **CRITICAL** |
| 4 | end_conversation DELETE → session_reset_at 的过渡期时序竞争 | HIGH |
| 5 | ScheduledTask.agent_hash 默认空字符串 → 旧任务迁移缺失 | HIGH |
| 6 | ChatInput 签名变更破坏所有调用方 | HIGH |
| 7 | dual-write 无事务保证 | HIGH |
| 8 | ConversationSession 表在 ChatHistory + session_id 后成为冗余 | MEDIUM |
| 9 | WeChat 10 条消息限制在统一后丢失 | MEDIUM |
| 10 | pre_hook 在 WeChat 管道中的注入时机未明确 | MEDIUM |
| 11 | end_conversation 迁移后 WeChatMessage 语义变化 | MEDIUM |
| 12 | SQLite DDL 无 IF NOT EXISTS → 重复执行报错 | MEDIUM |
| 13 | _auto_save_current_session 删除后的孤儿数据 | LOW |
| 14 | Web → 微信模式的 UX 向后兼容风险 | LOW |
| 15 | 附件方案缺少 VFS 生命周期管理 | LOW |

## 关键建议

1. **在删除 AgentService 前，先搜索所有 `AgentService`、`agent.chat`、`agent.chat_with_tools` 引用**（方案声称会做但遗漏了 `message_compactor.py:669`）

2. **步骤 A 必须同步修改 `_load_history()` 加 channel 过滤**，否则步骤 B 双写后立即出现跨渠道消息泄露

3. **在目标 SQLite 版本上实测 JSON `->>` 操作符**，或改用 `json_extract()` 替代 `.astext`

4. **步骤 B 双写前，先执行已有 ScheduledTask 的 agent_hash/channel 数据迁移**

5. **ChatInput 签名变更需要兼容过渡期**（deprecation warning → 再删除旧签名）
