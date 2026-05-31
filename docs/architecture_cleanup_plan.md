# FeClaw 架构清理计划 v1

## 目标
1. 删除 AgentService（纯透传层）
2. ChatService 统一所有渠道的对话生命周期
3. 统一历史存储为 ChatHistory（淘汰 WeChatMessage）
4. 前置钩子(pre_hook)机制替代协议层去重

---

## 改动清单

### 1️⃣ 删除 AgentService

**文件**: `services/agent_service.py` — 删除整个文件

**影响**: 
- `services/chat_service.py`: `self.agent = AgentService()` 改为直接创建：
  ```python
  from services.agent_tools_service import AgentToolsService
  from services.agent_executor import AgentExecutor
  self.tools = AgentToolsService(agent_hash)
  self.executor = AgentExecutor(agent_hash, self.tools)
  self.workspace_root = get_agent_workspace_root(agent_hash)
  ```
- `routers/wechat.py`: 
  - `agent = chat_service.agent` → `agent = chat_service.executor`（但 WeChat 应改用 ChatService.chat()，不直接调 executor）
- 其他引用 `agent.chat_with_tools` 的地方统一改为 `executor.chat_with_tools`

---

### 2️⃣ ChatHistory 加 meta 列

**文件**: `models/database.py`

```python
class ChatHistory(Base):
    ...
    meta = Column(JSON, nullable=True, default=None)  # 渠道附加属性
    # wechat 示例: {"wechat_metadata": {"msg_id": "wx_xxx", "client_id": "uuid"}}
    # web 示例:    {"web_metadata": {"entry": "homepage"}}
```

**文件**: `services/chat_service.py:_save_conversation()`

```python
def _save_conversation(self, user_input, response, meta=None):
    ...
    # 写入时带上 meta
    ChatHistory(role="user", content=user_input, channel=self.channel, meta=meta)
```

---

### 3️⃣ 前置钩子（pre_hook）机制

**设计**：

```python
# 钩子签名
PreProcessResult = Optional[str]  # None=继续, ""=静默终止, "文本"=回复并跳过LLM
PreProcessHook = Callable[[str, Dict, str], Awaitable[PreProcessResult]]
# 参数: (channel, meta, user_input) → 返回

class ChatService:
    def __init__(self, agent_hash, channel, pre_process_hook=None):
        self._pre_process_hook = pre_process_hook
    
    async def chat(self, user_input, meta=None):
        # ① 前置钩子
        if self._pre_process_hook:
            result = await self._pre_process_hook(self.channel, meta, user_input)
            if result is not None:
                if result == "":  # 静默终止
                    return
                yield ChatEvent(type=ChatEventType.TEXT, content=result)
                yield ChatEvent(type=ChatEventType.DONE, content=result)
                return
        # ② 正常流程（扣分 → build_prompt → 历史 → LLM → 工具）
        # ③ 保存 ChatHistory（含 meta）
        # ④ 后置钩子（session memory, user profile）
```

**三种返回值**：

| 返回值 | 含义 | 触发场景 |
|:------|:-----|:---------|
| `None` | 不干预，继续 | 正常消息 |
| `""` (空字符串) | 静默终止本轮请求 | 微信去重 |
| `"文本"` | 用此文本回复，跳过所有 LLM/后置 | 限流/黑白名单 |

---

### 4️⃣ 微信去重钩子

**文件**: `routers/wechat.py`

```python
def build_wechat_dedup_hook():
    async def dedup_hook(channel, meta, user_input):
        if meta and "wechat_metadata" in meta:
            msg_id = meta["wechat_metadata"].get("msg_id")
            if msg_id:
                # 查 ChatHistory 是否有同 msg_id 的 user 消息
                with get_session() as db:
                    from sqlalchemy import func
                    existing = db.query(ChatHistory).filter(
                        ChatHistory.channel == "wechat",
                        func.json_extract(ChatHistory.meta, '$.wechat_metadata.msg_id') == msg_id
                    ).first()
                    if existing:
                        return ""  # 静默终止
        return None
    return dedup_hook

# 使用
chat_service = ChatService(
    agent_hash=agent_hash, 
    channel="wechat",
    pre_process_hook=build_wechat_dedup_hook()
)
await chat_service.chat(user_input, meta={"wechat_metadata": {"msg_id": msg_id}})
```

---

### 5️⃣ WeChat 历史加载移入 ChatService

**文件**: `services/chat_service.py:_load_history()` 

```python
async def _load_history(self):
    # 改为统一从 ChatHistory 加载，不再按 channel 分流
    with get_session() as db:
        records = db.query(ChatHistory).filter(
            ChatHistory.user_id == int(self.user_id),
            ChatHistory.agent_hash == self.agent_hash
        ).order_by(ChatHistory.created_at.asc()).limit(MAX_HISTORY_MESSAGES * 2).all()
        self.context.history = [
            {"role": r.role, "content": r.content}
            for r in records
        ]
```

**文件**: `routers/wechat.py` — 删除 120 行历史加载逻辑，改为：
```python
# WeChat 不再自己加载历史
# ChatService.chat() 的 _load_history() 统一处理
# 但保留 history 过滤逻辑（清理 XML 标签等）合并到 ChatService
```

---

### 6️⃣ 微信消息写入 ChatHistory + 保留 WeChatMessage 写入

**文件**: `services/wechat_service.py:_save_message()` 或 `routers/wechat.py:stream_ai_service()`

在 WeChat 回复完成后，调用 ChatService 的 `_save_conversation()` 同步写入 ChatHistory：
```python
# stream_ai_service 末尾（已有后置钩子处扩展）
chat_service._save_conversation(
    user_input, 
    full_response, 
    meta={"wechat_metadata": {"msg_id": msg_id, "client_id": client_id}}
)
```

WeChatMessage 写入保持不变（暂不删除，逐步迁移）。

---

### 7️⃣ WeChat stream_ai_service → ChatService.chat()

**长远目标**（本次可选）：
- stream_ai_service 的 Step 流 → 改为调用 ChatService.chat() 产出 ChatEvent 流
- 在 WeChat channel renderer 层将 ChatEvent 翻译为 Step 显示格式
- 保留 buffer/限流/typing 等 WeChat 特有逻辑在 renderer 层

**本次阶段性目标**：
- 保留现有 Step 流，只把后置钩子和历史加载移入 ChatService
- 增加 pre_hook 参数
- pre_hook + meta 写入 ChatHistory 作为通道

---

## 执行顺序

1. **ChatService.meta 列 + pre_hook 机制**（基础，不破坏现有功能）
2. **ChatService 直接握 executor**（删除 AgentService）
3. **WeChat 去重改用 pre_hook**（去掉 WeChatMessage 去重依赖）
4. **WeChat 历史加载移入 ChatService**
5. **WeChat 写入 ChatHistory**（双写，逐步淘汰 WeChatMessage）
6. **清理 WeChatMessage 表**（可选，等数据迁移完成后）

每步可独立部署测试，不搞大爆炸。

---

## 风险点

| 步骤 | 风险 | 缓解措施 |
|:----|:----|:---------|
| 删 AgentService | 其他文件有未发现的引用 | 全局搜索 `AgentService` |
| pre_hook 设计 | 对 ChatEvent 流不熟悉引入 bug | 先加参数，默认 None |
| 微信去重迁移 | 漏掉某条去重导致重复回复 | 保留旧去重逻辑一周，双保险 |
| 历史加载统一 | ChatHistory 中 WeChat 数据缺失 | 需要数据迁移或从 WeChatMessage 补写 |

---

## 分析发现的问题补充（2026-05-31 追加）

### 1. SQLite JSON 查询实际可用
Claude Code 分析误报 SQLite 3.31 不支持 `json_extract`。**实测 3.31.1 完全支持**。NoSQLite JSON 列 + 查询均可正常工作。

### 2. ChatHistory.channel 列未迁移
模型 `models/database.py:358` 有 `channel` 列定义，但 SQLite 数据库实际**无此列**。
加 `meta` 列时需同步执行：
```sql
ALTER TABLE chat_history ADD COLUMN channel VARCHAR(16);
ALTER TABLE chat_history ADD COLUMN meta TEXT;  -- SQLite JSON 存为 TEXT
```

### 3. SchedulerService 使用 AgentService(user_id)
`services/scheduler_service.py:337, 787` 两处调用了 `AgentService(user_id).chat()`（非 `chat_with_tools`）。
参数语义错误：`user_id` 被当作 `agent_hash` 传入，碰巧能工作。
删除 AgentService 前需要：将 `chat()` 逻辑迁移到 ChatService 或独立方法。

### 4. end_conversation 的 DELETE 依赖
WeChat "新会话"机制：
- `end_conversation` 工具 → 删除 WeChatMessage 表中该 Agent 的所有记录 → `session_reset_at` 标记
- 迁移到 ChatHistory 后不能 DELETE（永久记录）
- 改为：`_load_history()` 加 `WHERE created_at > session_reset_at` 过滤

**Web 的会话管理完全不同**：
- `FeClawChatService` 用 `ConversationSession` 表 + `session_id`
- 新会话 = 新 session_id，不涉及数据删除
- 迁移不影响 Web

### 5. 修订执行顺序

```
A. ChatHistory 加 meta + channel 列 + 索引（零破坏）
B. 双写：WeChat 消息同时写入 WeChatMessage + ChatHistory
C. 历史加载：ChatService._load_history() 先查 ChatHistory，fallback WeChatMessage
D. 去重：同时查 ChatHistory.meta + WeChatMessage.msg_id 双保险过渡
E. 删除 AgentService（不影响核心流程）
F. 退役 WeChatMessage（end_conversation 改为 session_reset_at 软标记）
```

### 6. Web vs WeChat 会话管理对比

| | WeChat | Web (FeClawChatService) |
|:---|:------|:----------------------|
| 会话载体 | WeChatMessage + binding.session_reset_at | ConversationSession + session_id |
| 新会话 | DELETE WeChatMessage + 写 session_reset_at | 新 ConversationSession ID |
| 历史加载 | 查 WeChatMessage WHERE created_at > reset | 查 ConversationSession.messages |
| 迁移方案 | ChatHistory 过滤 session_reset_at | 不变，ConversationSession 继续使用 |

---

### 7. 命名统一

**目标架构**：

```
                    ChatService（核心引擎）
                   /                    \
          WebChannelService      WeChatChannelService
             │                          │
           SSE 流                   iLink 协议
             │                          │
         Web 前端                  微信客户端
```

**重命名对照表**：

| 当前文件名/类名 | 新命名 | 说明 |
|:---------------|:------|:-----|
| `services/feclaw_chat_service.py` / `FeClawChatService` | `services/web_channel_service.py` / `WebChannelService` | Web 渠道适配器，ChatEvent → SSE |
| `routers/wechat.py` 中的 `stream_ai_service()` | `services/wechat_channel_service.py` / `WeChatChannelService`（拆出独立文件） | WeChat 渠道适配器，ChatEvent → 微信 |

**注意**：`services/wechat_service.py` / `WeChatService`（微信协议层）**不是渠道适配器**，它是 iLink 协议的具体实现（轮询、发消息、二维码认证），不需要改名。未来命名规范：

| 名称 | 职责 |
|:----|:-----|
| `*ChannelService` | 渠道适配器：内部协议（ChatEvent）↔ 外部协议（SSE/微信/飞书） |
| `ChatService` | 核心引擎：对话生命周期管理，与渠道无关 |
| `*ProtocolService` 或 `*Client` | 具体外部协议实现（iLink、WebSocket） |

---

### 8. Web 默认入口改为微信模式（中远期）

**现状**：
- Web 是传统AI聊天网站模式：侧边栏选会话、每会话独立 session_id
- WeChat 是单窗口模式：没有 UI 选择旧会话，靠 `session_reset_at` 切割

**目标**：
- Web 默认入口也改为单窗口模式，行为与微信一致：
  - 打开页面直接进入当前活跃会话，不显示会话列表
  - "新对话" = 写 `session_reset_at`，不再新建 session_id
  - 历史消息通过 AI 自然承接（session memory），不靠侧边栏手动切换
- 保留侧边栏切换旧会话作为备用功能（可选）

**依赖**：
- 需要 ChatHistory 统一存储已完成（步骤 A-F）
- 需要 ChatService 的 `_load_history()` 支持 `session_reset_at` 过滤
- 对前端 UI 改动较大（Jinja2 模板 → SPA 或类微信 UI）

**优先级**：中远期，在基础架构清理完成后进行。

---

### 9. 附件（图片/文件/语音）作为一等数据传入 ChatService

**问题**：
- 当前 Web 和 WeChat 都在通道层将图片转为文本描述后再传入 ChatService
- 到 ChatService 时，"用户只发了图" 这个信号已丢失
- SR 无法基于原始附件做路由决策（如纯图片 → 先回复再缓存分析）
- 附件处理逻辑在通道层重复实现且不一致

**方案**：
```python
# 新的 chat() 签名
class Attachment(BaseModel):
    type: str               # "image" | "file" | "voice" | "video"
    url: str                # 存储 URL 或 VFS 路径
    mime_type: Optional[str]  # 如 "image/jpeg"
    description: Optional[str]  # 预识别描述（可选，ChatService 可后补）

class ChatInput(BaseModel):
    text: str                     # 纯文本（可以为空）
    attachments: List[Attachment]  # 附件列表（可以为空）
    meta: Dict                    # 渠道元数据

await chat_service.chat(ChatInput(
    text="这道题怎么做？",
    attachments=[Attachment(type="image", url="vfs://...", mime_type="image/jpeg")],
    meta={"wechat_metadata": {"msg_id": "wx_123"}}
))
```

**ChatService 内部流程**：
```
chat(ChatInput)
  │
  ├── pre_hook(channel, input.meta, input.text)
  │
  ├── SR 路由
  │     ├── text="" 且有 attachments → "纯附件消息"
  │     ├── text="" 且无 attachments → 特殊情况
  │     └── text 非空 → 正常文本路由
  │
  ├── 图片预识别（如有 image attachment 且无 description）
  │     └── 4D 并行分析 → 回填 description
  │
  ├── 构建提示词
  │     └── 附件信息注入（含预识别结果）
  │
  ├── AgentExecutor.chat_with_tools()
  │
  ├── _save_conversation()
  │
  └── 后置钩子
```

**好处**：
- SR 完全与渠道解耦，不关心图片是微信来的还是 Web 来的
- 通道层只需要做"协议转内部格式"，不需要做 AI 预处理
- 图片/文件/语音的处理逻辑统一在 ChatService，所有渠道自动受益
- 微信的"纯图片先回复再缓存分析"模式可以内置在 ChatService

**依赖**：
- 需要 `ChatInput` 数据模型
- WebChannelService：上传图片到 VFS 后，传 `ChatInput(text=user_text, attachments=[image])`，不再自己调 Qwen
- WeChatChannelService：微信图片消息转为 `ChatInput(text="", attachments=[image])`，让 ChatService 内部走 4D + SR
- SR 路由需新增 `input_type` 感知（text_only / image_only / mixed / file_only）

---

### 10. session_id 命名空间隔离 + channel 不可退役

**session_id 格式**（仅为调试便利，不做路由决策）：
```
{channel}_{identifier}
```
- Web 当前会话: `web_sess_abc123`
- Web 未来固定会话: `web_main`
- WeChat: `wechat_main`
- （未来如果扩展）飞书: `feishu_main`

**channel 列**（关键路由字段）：
- 用于：选择 pre_hook、输出格式、渠道专属配置
- 消息渠道选择不依赖 session_id 前缀（前缀仅为调试查看方便）
- 新渠道必须注册自己的 channel 标识

**ChatHistory 查询**：
```python
# 加载历史
query = db.query(ChatHistory).filter(
    ChatHistory.agent_hash == self.agent_hash,
    ChatHistory.session_id == session_id  # "wechat_main" / "web_sess_xxx"
)
if since:
    query = query.filter(ChatHistory.created_at > since)
```

### 11. 弃置 WeChat resume 功能

**删除内容**：
- `routers/wechat.py`: `_auto_save_current_session()` 函数
- `routers/wechat.py`: `_find_last_conversation()` 函数（如有）
- `routers/wechat.py`: `resume:` 命令的处理分支
- `routers/wechat.py`: 关联的 ConversationSession 读取逻辑

**理由**：
- 从未被实际使用（纯文字命令，用户不知道这个功能）
- 新架构的 session memory 提取已经覆盖了"记住之前聊过什么"的需求
- 用 `session_id=wechat_main` + `since=session_reset_at` 统一管理会话

---

### 12. ChatHistory 扩展：attachments + session_id 列 + 历史图片展示

**新增列**：

```python
class ChatHistory(Base):
    ...
    channel = Column(String(16), nullable=True, default=None)  # 已存在模型中但未迁移到 DB
    session_id = Column(String(32), nullable=True, index=True)  # 会话标识（wechat_main / web_sess_xxx）
    attachments = Column(JSON, nullable=True)  # [{type, url, mime_type, description}]
    meta = Column(JSON, nullable=True)  # {wechat_metadata: {msg_id, client_id}, ...}
```

**DB 迁移**：
```sql
ALTER TABLE chat_history ADD COLUMN channel VARCHAR(16);
ALTER TABLE chat_history ADD COLUMN session_id VARCHAR(32);
ALTER TABLE chat_history ADD COLUMN attachments TEXT;
ALTER TABLE chat_history ADD COLUMN meta TEXT;
CREATE INDEX idx_chat_history_session ON chat_history(session_id);
```

**历史图片展示流程**：
```
加载 ChatHistory
  ↓
渲染 message.attachments
  ├── type="image" → SSE event: image  {url: "/api/v0.2/vfs/view?path=..."}
  └── 无 attachments → 纯文本展示
  ↓
前端显示图片（通过 VFS 查看接口）
```

**VFS 查看接口**（新增）：
```python
@router.get("/api/v0.2/vfs/view")
async def view_vfs_file(path: str, user_id: int = Depends(get_current_user)):
    """供前端展示图片用"""
    return FileResponse(fs_path, media_type=mime_type)
```

---

### 13. 修复 SchedulerService 参数错误

**问题**：`services/scheduler_service.py:337, 787` 两处用 `AgentService(user_id)`（user_id 被当 agent_hash 传）。
`chat()` 方法碰巧不检查 agent_hash 有效性，所以不报错，但行为错误（Agent 配置不正确）。

**修复方案**：
- 查 `ScheduledTask.user_id` → 找到对应的 `WeChatBinding.agent_hash` 或 `AgentProfile.hash`
- 改为使用正确的 agent_hash
- 删除 AgentService 后，改为通过 ChatService 发送

```python
# 修复后
from services.chat_service import ChatService

# 先查出正确的 agent_hash
from models.database import WeChatBinding
binding = db.query(WeChatBinding).filter(
    WeChatBinding.user_id == user_id
).first()
from services.chat_service import ChatService
chat_service = ChatService(agent_hash=task.agent_hash, channel=task.channel)
async for event in chat_service.chat(ChatInput(text=task.content)):
    ...
```

**修正设计思路**：定时任务不应该是"后台跑个 LLM"，而是 **Agent 主动给用户发消息**。这意味着它应该走完整生命周期：

```
每天早 7 点任务
  │
  ├── ChatService.chat(ChatInput(text="[定时任务] 早上好+复习单词"))
  │     ├── _load_history() → 加载最新会话上下文（昨晚的物理题）
  │     ├── AgentExecutor → 有工具权限（查生词本）
  │     ├── _save_conversation() → 存入 ChatHistory
  │     └── 后置钩子
  │
  ├── ChannelService.push_message() → 推给用户
  │
  └── 用户回复时自然承接："早，那道题我想通了..."
```

所以 `ScheduledTask` 的 `agent_hash` 和 `channel` 字段直接使用就可以了，不需要兜圈子查 binding。函数签名改为：

```python
# 旧
async def execute_task_tool_flow(user_id: str, task_content: str, context_messages):
    agent = AgentService(user_id)  # 参数错误

# 新
async def execute_scheduled_task(task: ScheduledTask):
    chat_service = ChatService(
        agent_hash=task.agent_hash,   # ✅ 直接用表里的字段
        channel=task.channel or "wechat",
        proactive=True                # 主动消息标记
    )
    response = ""
    async for event in chat_service.chat(ChatInput(
        text=f"[定时任务] {task.content}"
    )):
        if event.type == ChatEventType.TEXT:
            response += event.content
        elif event.type == ChatEventType.DONE:
            break
    # 通过渠道推送给用户
    channel_service = get_channel_service(task.channel)
    await channel_service.push_message(user_id, response, session_id="wechat_main")
```

---

### 14. message_compactor.py 的 AgentService 引用

**位置**：`services/message_compactor.py:669`

```python
async for chunk in agent.chat_with_tools(internal_messages):
```

**问题**：方案第 1 节（删除 AgentService）遗漏了这个引用。MessageCompactor 在压缩过程中需要让 Agent 执行工具调用（如总结后写入 memory 文件），不适合走完整的 ChatService 生命周期（pre_hook、历史加载、会话保存）。

**修复**：改为直接使用 AgentExecutor（与 spawn_subagent 模式一致）：

```python
# 旧
from services.agent_service import AgentService
agent = AgentService(agent_hash)
async for chunk in agent.chat_with_tools(messages):

# 新
from services.agent_executor import AgentExecutor
executor = AgentExecutor(agent_hash, tools, blocked_tools=["web_search", "spawn_subagent", ...])
async for step in executor.chat_with_tools(messages):
    ...
```

---

### 15. _load_history() 必须加 channel 过滤

**问题**：当前 `ChatService._load_history()` 的查询条件是 `user_id + agent_hash`，没有 `channel` 过滤。步骤 B（WeChat 双写到 ChatHistory）之后，同一 user_id+agent_hash 下会同时有 `channel="web"` 和 `channel="wechat"` 的记录。Web 加载历史会看到微信消息。

**修复**（步骤 A 必须同步做）：

```python
def _load_history(self, session_id, since=None):
    query = db.query(ChatHistory).filter(
        ChatHistory.user_id == int(self.user_id),
        ChatHistory.agent_hash == self.agent_hash,
        ChatHistory.channel == self.channel,  # ← 必须加
        ChatHistory.session_id == session_id
    )
    if since:
        query = query.filter(ChatHistory.created_at > since)
    return query.order_by(ChatHistory.created_at.asc()).limit(40).all()
```

---

### 16. SQLite JSON 查询不兼容性（CRITICAL）

**问题**：方案第 4 节 pre_hook 去重查询中使用 `ChatHistory.meta["wechat_metadata"]["msg_id"].astext`。SQLAlchemy 的 `.astext` 在 SQLite 上翻译为 `->>` 操作符，该操作符需要 SQLite 3.38+。Ubuntu 20.04 的 SQLite 3.31.1 不支持。

**修复**（已验证），改用 `func.json_extract()`：

```python
from sqlalchemy import func

# ✅ 正确（兼容 SQLite 3.31+）
existing = db.query(ChatHistory).filter(
    ChatHistory.channel == "wechat",
    func.json_extract(ChatHistory.meta, '$.wechat_metadata.msg_id') == msg_id
).first()

# ❌ 错误（需要 SQLite 3.38+）
# ChatHistory.meta["wechat_metadata"]["msg_id"].astext == msg_id
```

---

### 17. ScheduledTask 旧数据迁移

**问题**：`ScheduledTask.agent_hash` 默认值为空字符串 `""`，`channel` 可为 NULL。直接使用这些值构造 `ChatService(agent_hash="")` 会失败。

**修复**（在步骤 13 执行前，先做数据迁移）：

```sql
UPDATE scheduled_tasks SET agent_hash = (
    SELECT agent_hash FROM wechat_bindings
    WHERE user_id = scheduled_tasks.user_id LIMIT 1
) WHERE agent_hash = '' OR agent_hash IS NULL;

UPDATE scheduled_tasks SET channel = 'wechat'
WHERE channel IS NULL;
```

并更新 `create_reminder()` 函数确保新任务也写入 `agent_hash` 和 `channel`。

---

### 18. ChatInput 签名变更过渡策略

**问题**：`chat()` 签名从 `chat(user_input, image_url, skip_history)` 改为 `chat(ChatInput)` 是破坏性变更。三个调用方必须同时修改。

**策略**：分两阶段

**第一阶段**（新增支持，保留旧签名）：

```python
class ChatInput:
    """统一输入模型"""
    ...

class ChatService:
    async def chat(
        self,
        user_input: Optional[str] = None,
        input: Optional[ChatInput] = None,  # 新参数
        image_url: Optional[str] = None,    # 兼容旧参数
        skip_history: bool = False,          # 兼容旧参数
    ):
        if input:  # 新路径
            actual_input = input
        else:  # 旧路径 → 自动转换
            import warnings
            warnings.warn("legacy chat() signature, use ChatInput instead", DeprecationWarning)
            actual_input = ChatInput(
                text=user_input or "",
                attachments=[Attachment(type="image", url=image_url)] if image_url else []
            )
```

**第二阶段**（清理旧签名，删除兼容代码）。两个阶段间保持至少一个发布周期。

---

### 19. 微信去重增强：msg_id + 文本去重

**问题**：当前去重仅依赖 `msg_id`（微信分配），如果微信 SDK 偶尔变异（如 msg_id 重置或变更），重复消息可能穿透。

**增强方案**：pre_hook 同时检查：
1. `msg_id` 是否已存在（现有逻辑）
2. 前 N 条消息中是否有文本完全相同的消息（内容去重）

```python
async def wechat_dedup_hook(channel, meta, user_input):
    if channel != "wechat":
        return None
    
    wetchat_meta = meta.get("wechat_metadata", {})
    msg_id = wetchat_meta.get("msg_id")
    
    with get_session() as db:
        # ① msg_id 去重
        if msg_id:
            existing = db.query(ChatHistory).filter(
                ChatHistory.session_id == "wechat_main",
                func.json_extract(ChatHistory.meta, '$.wechat_metadata.msg_id') == msg_id
            ).first()
            if existing:
                return ""  # 静默终止
        
        # ② 文本去重（前 3 条 msg 的比较）
        recent = db.query(ChatHistory).filter(
            ChatHistory.session_id == "wechat_main",
            ChatHistory.role == "user"
        ).order_by(ChatHistory.created_at.desc()).limit(3).all()
        
        if any(r.content == user_input for r in recent):
            return ""  # 历史去重：文本与最近消息相同
```

**注意**：文本去重仅在 WeChat channel 生效，Web 不需要（Web 无此场景）。

---

### 20. 附件哈希去重

**问题**：同一用户多次发送同一张图片（如不同来源转发相同表情包），每次都会重新下载并保存到 VFS，浪费存储空间。

**方案**：VFSMediaService 在保存附件前计算文件哈希（SHA256），检查 VFS 是否已有同哈希文件：

```python
class VFSMediaService:
    """附件存储服务（含哈希去重）"""
    
    DEDUP_DIR = "/uploads/dedup/"  # 去重目录，按哈希存储
    
    async def save_attachment(self, agent_hash, raw_data, mime_type):
        file_hash = hashlib.sha256(raw_data).hexdigest()
        dedup_path = f"{self.DEDUP_DIR}{file_hash[:2]}/{file_hash}.{ext}"
        
        # 检查是否已存在
        tools = AgentToolsService(agent_hash)
        existing_key = f"agents/{agent_hash}{dedup_path}"
        if tools.storage.file_exists(existing_key):
            return f"vfs://{dedup_path}"
        
        # 不存在则保存
        tools.vfs.write(dedup_path, raw_data)
        return f"vfs://{dedup_path}"
```

适用范围：图片、文件、语音等所有附件。哈希去重可以节省重复表情包、相同截图等场景的存储成本和上传带宽。

---

### 21. 再审修正（2026-05-31 reaudit 补充）

以下为第二次审计发现的遗漏和错误修正。

#### 21.1 §17 迁移 SQL 类型不匹配（CRITICAL）

`scheduled_tasks.user_id` 是 `VARCHAR(32)`，`wechat_bindings.user_id` 是 `INTEGER`。**SQLite 中不会匹配**，SQL 静默执行 0 行。

```sql
-- ❌ 错误：类型不匹配，WHERE 永不成立
UPDATE scheduled_tasks SET agent_hash = (
    SELECT agent_hash FROM wechat_bindings
    WHERE user_id = scheduled_tasks.user_id LIMIT 1
) WHERE agent_hash = '' OR agent_hash IS NULL;

-- ✅ 正确：显式类型转换
UPDATE scheduled_tasks SET agent_hash = (
    SELECT wb.agent_hash FROM wechat_bindings wb
    WHERE CAST(wb.user_id AS TEXT) = scheduled_tasks.user_id LIMIT 1
) WHERE agent_hash = '' OR agent_hash IS NULL;
```

#### 21.2 §12 DDL 增加列 existence check（CRITICAL）

如果 `channel` 列已存在，`ALTER TABLE ADD COLUMN` 报错。改用 Python 检查：

```python
from sqlalchemy import inspect
inspector = inspect(engine)
existing_cols = [c['name'] for c in inspector.get_columns('chat_history')]

for col_name, col_type in [('channel', 'VARCHAR(16)'), ('session_id', 'VARCHAR(32)'),
                           ('attachments', 'TEXT'), ('meta', 'TEXT')]:
    if col_name not in existing_cols:
        conn.execute(text(f"ALTER TABLE chat_history ADD COLUMN {col_name} {col_type}"))
```

#### 21.3 §14 message_compactor 补充 tools 构造（CRITICAL）

替换 AgentService 时需要先构造 `AgentToolsService`：

```python
# 完整替换方案
from services.agent_tools_service import AgentToolsService
from services.agent_executor import AgentExecutor

# ⚠️ 不能使用 SUBAGENT_BLOCKED_TOOLS（它禁用了 file_write/delete/append）
# pre_compact 场景需要 Agent 写文件保存上下文
PRE_COMPACT_BLOCKED_TOOLS = [
    "spawn_subagent",
    "end_conversation",
    "create_cron_job",
    "schedule_reminder",
]

tools = AgentToolsService(agent_hash)
executor = AgentExecutor(agent_hash, tools, blocked_tools=PRE_COMPACT_BLOCKED_TOOLS)
async for step in executor.chat_with_tools(messages):
    ...
```

#### 21.4 §13 补充 `generate_reminder_content_async` 迁移（HIGH）

方案 §13 只修复了 `execute_task_tool_flow`，但 `scheduler_service.py:789` 还有第二处 `AgentService(user_id)`：

```python
# services/scheduler_service.py:775-808
async def generate_reminder_content_async(user_id: str, task_content: str) -> str:
    agent = AgentService(user_id)  # ← 这里也漏了
    async for chunk in agent.chat(messages, stream=False):
```

该函数只做纯 LLM 调用（无工具），迁移到 `ChatService.chat(ChatInput(...))`：

```python
async def generate_reminder_content(task_or_dict: Union[ScheduledTask, dict]):
    """生成定时提醒内容。接受 ScheduledTask 对象或 dict（兼容两处调用方）"""
    if isinstance(task_or_dict, dict):
        agent_hash = task_or_dict.get("agent_hash") or ""
        channel = task_or_dict.get("channel") or "wechat"
        content = task_or_dict.get("content", "")
    else:
        agent_hash = task_or_dict.agent_hash
        channel = task_or_dict.channel or "wechat"
        content = task_or_dict.content
    
    chat_service = ChatService(
        agent_hash=agent_hash,
        channel=channel,
    )
    response = ""
    async for event in chat_service.chat(ChatInput(text=content)):
        if event.type == ChatEventType.TEXT:
            response += event.content
        elif event.type == ChatEventType.DONE:
            break
    return response
```

#### 21.5 §15 明确 `_load_history()` 参数来源（HIGH）

`session_id` 和 `since` 从 `ChatService.__init__` 传入，与 `channel` 同级：

```python
class ChatService:
    def __init__(self, agent_hash, channel, session_id=None, since=None,
                 pre_process_hook=None):
        self.session_id = session_id  # "wechat_main" / "web_sess_xxx"
        self.since = since            # session_reset_at（WeChat 用）
        ...

    def _load_history(self):
        query = db.query(ChatHistory).filter(
            ChatHistory.user_id == int(self.user_id),
            ChatHistory.agent_hash == self.agent_hash,
            ChatHistory.channel == self.channel,
            ChatHistory.session_id == self.session_id
        )
        if self.since:
            query = query.filter(ChatHistory.created_at > self.since)
        ...
```

渠道传入方式：

```python
# WeChat
binding = db.query(WeChatBinding).filter(...).first()
ChatService(
    agent_hash=agent_hash,
    channel="wechat",
    session_id="wechat_main",
    since=binding.session_reset_at,  # 新会话切割时间点
)

# Web
ChatService(
    agent_hash=agent_hash,
    channel="web",
    session_id="web_sess_abc123",
)
```

#### 21.6 §5 补充 session_reset_at 过滤说明（HIGH）

`since` 参数在 WeChat 场景下就是 `WeChatBinding.session_reset_at`。`end_conversation` 工具设置 `session_reset_at` 后，下一次 ChatService 查询历史时自动忽略旧消息。

过渡期注意事项：`end_conversation` 应先写 `session_reset_at` 再删 WeChatMessage，确保时序正确。

#### 21.7 §11 补充清理 autosave 孤儿数据 SQL（HIGH）

```sql
DELETE FROM conversation_sessions WHERE session_id LIKE 'autosave-%';
```

#### 21.8 §19 文本去重改为 AND 逻辑（MEDIUM）

原方案文本去重窗口过宽。修正为准确的 **AND 逻辑**——msg_id 匹配 AND 文本匹配，两者同时满足才视为重复：

```python
async def wechat_dedup_hook(channel, meta, user_input):
    if channel != "wechat":
        return None
    
    wechat_meta = meta.get("wechat_metadata", {})
    msg_id = wechat_meta.get("msg_id")
    
    with get_session() as db:
        msg_id_match = False
        if msg_id:
            # ⚠️ 闭包中无 self，用 channel 过滤（不依赖 session_id）
            existing = db.query(ChatHistory).filter(
                ChatHistory.channel == "wechat",
                func.json_extract(ChatHistory.meta, '$.wechat_metadata.msg_id') == msg_id
            ).first()
            msg_id_match = existing is not None
        
        # 仅检查上一条 user 消息（避免误杀"继续"、"然后呢"）
        recent = db.query(ChatHistory).filter(
            ChatHistory.channel == "wechat",
            ChatHistory.role == "user"
        ).order_by(ChatHistory.created_at.desc()).first()
        text_match = recent and recent.content == user_input
        
        if msg_id_match and text_match:
            # ✅ 只有两个条件同时满足才视为重复
            return ""
        
        if msg_id_match and not text_match:
            # ⚠️ msg_id 重复但文本不同→可能是微信 server 误重用 msg_id
            logger.warning(f"[WeChat] msg_id collision: {msg_id} but text differs")
        
        return None
```

#### 21.9 §12 VFS 查看接口添加路径遍历防护（MEDIUM）

```python
@router.get("/api/v0.2/vfs/view")
async def view_vfs_file(path: str, user_id: int = Depends(get_current_user)):
    import os
    # 路径验证：不允许 .. 跳转
    sanitized = os.path.normpath(path).lstrip('/')
    if '..' in sanitized or sanitized.startswith('..'):
        raise HTTPException(400, "Invalid path")
    
    # 限制在用户的 VFS 根目录
    user_vfs_root = os.path.join(settings.VFS_ROOT, str(user_id))
    full_path = os.path.join(user_vfs_root, sanitized)
    if not full_path.startswith(user_vfs_root):
        raise HTTPException(403, "Path traversal denied")
    
    return FileResponse(full_path, media_type=guess_type(path)[0] or 'application/octet-stream')
```

#### 21.10 §20 附件哈希去重添加引用计数（MEDIUM）

哈希去重目录标记为只读，Agent 的 `file_write/file_delete` 工具不可操作此目录下的文件：

```python
class VFSMediaService:
    DEDUP_DIR = "/uploads/dedup/"  # 只读保护目录
    
    def is_protected_path(self, path):
        return path.startswith(self.DEDUP_DIR)
```

在 VFS 写入工具检查路径：
```python
if is_protected_path(path):
    return "Error: 无法操作受保护的去重文件目录"
```

---

### 22. 三审修正（2026-05-31 reaudit-3 补充）

#### 22.1 ChatService.__init__ 统一签名（HIGH）

消除 §3、§15、§21.5 的碎片化，在**一个位置**集中展示完整签名：

```python
class ChatService:
    """核心 AI 对话引擎"""
    
    def __init__(
        self,
        agent_hash: str,              # Agent 4 位 hash
        channel: str,                 # "web" | "wechat" | "feishu"
        session_id: Optional[str] = None,  # "wechat_main" | "web_sess_abc"
        session_reset_at: Optional[datetime] = None,  # 新会话切割线（WeChat）
        pre_process_hook: Optional[Callable] = None,  # 前置钩子
    ):
        self.agent_hash = agent_hash
        self.channel = channel
        self.session_id = session_id      # 历史加载过滤用
        self.session_reset_at = session_reset_at  # history where created_at > 此值
        self.pre_process_hook = pre_process_hook
```

**变更说明**：
- `since` 参数更名为 `session_reset_at`，语义更清晰
- `session_id` 和 `session_reset_at` 作为实例属性，不在 `_load_history()` 中接受函数参数
- `_load_history()` 无参数，直接读取实例属性：

```python
def _load_history(self):
    query = db.query(ChatHistory).filter(
        ChatHistory.user_id == int(self.user_id),
        ChatHistory.agent_hash == self.agent_hash,
        ChatHistory.channel == self.channel,
        ChatHistory.session_id == self.session_id
    )
    if self.session_reset_at:
        query = query.filter(ChatHistory.created_at > self.session_reset_at)
    return query.order_by(ChatHistory.created_at.asc()).limit(MAX_HISTORY_MESSAGES).all()
```

#### 22.2 §17 `create_reminder()` 指引修正（MEDIUM）

`create_reminder()` 函数已有 `agent_hash` 和 `channel` 参数并写入 DB。真正需要检查的是**调用方**（`schedule_reminder`、`create_cron_job` 等工具函数）是否传了这两个参数。

**检查清单**：
- `services/tools/scheduler_tools.py`: `schedule_reminder()` → 传 `agent_hash`? 传 `channel`?
- `services/tools/scheduler_tools.py`: `create_cron_job()` → 同上
- `services/scheduler_service.py`: line 491 → `elif task_type == "task":` 分支

#### 22.3 §13 追踪 `_execute_scheduled_task` 调度入口（LOW）

`scheduler_service.py:114` 通过 APScheduler 调度 `_execute_scheduled_task`，它内部调用 `execute_task_tool_flow`。重命名后需确认：

```python
# 旧
_scheduler.add_job(_execute_scheduled_task, ...)  # 内部调 execute_task_tool_flow

# 新 — 确认 _execute_scheduled_task 内部调 execute_scheduled_task
_scheduler.add_job(_execute_scheduled_task, ...)  # 函数体已适配新签名
```

#### 22.4 DDL 迁移脚本 engine 来源说明（LOW）

```python
# 正确获取 engine 的方式
from models.database import SessionLocal
engine = SessionLocal().get_bind()
inspector = inspect(engine)
```

#### 22.5 拼写修正（MEDIUM）

`wetchat` → `wechat`（§21.8 `meta` 键访问）。

#### 22.6 AND 去重逻辑说明（MEDIUM）

审 #6 指出 AND 逻辑下文本检查几乎冗余——确实如此。这是**设计决定的冗余**：msg_id 是全球唯一的，文本检查作为安全网不预期经常触发。保留 AND 逻辑，不改为 OR（避免误杀"继续"等正常重复文本）。

---

### 23. Subagent 权限体系（Least Privilege）

**问题**：当前 `SUBAGENT_BLOCKED_TOOLS` 一刀切禁止子Agent的全部写入能力，导致子Agent"什么都干不了"。
`message_compactor` 的 pre_compact 需要写文件，但无法方便地获得不同权限集。

**方案**：按最小权限原则设计权限级别，`spawn_subagent` 接收 `permission_level` 参数：

```python
from enum import Enum

class SubagentPermission(str, Enum):
    """子Agent权限级别（递增）"""
    READONLY = "readonly"    # 默认：仅搜索/读取/总结
    STANDARD = "standard"    # 可读写文件
    FULL     = "full"        # 可执行命令、开子Agent

# 各级权限对应的工具许可
SUBAGENT_PERMISSION_SETS = {
    SubagentPermission.READONLY: {
        "blocked": [
            "spawn_subagent",
            "end_conversation",
            "create_cron_job",
            "schedule_reminder",
            "file_write",
            "file_delete",
            "file_append",
            "edit",
            "bash",
            "python_background",
        ]
    },
    SubagentPermission.STANDARD: {
        "blocked": [
            "spawn_subagent",
            "end_conversation",
            "create_cron_job",
            "schedule_reminder",
            "bash",
            "python_background",
        ]
        # 允许：file_write, file_delete, file_append, edit
    },
    SubagentPermission.FULL: {
        "blocked": [
            "spawn_subagent",  # 仅递归禁止
            "end_conversation",
        ]
        # 允许：file_write, edit, bash, python_background 等
    },
}
```

**spawn_subagent 工具**增加 `permission_level` 参数：

```python
def spawn_subagent(
    self,
    task: str,
    permission_level: str = "readonly",  # ← 新增
    ...
):
    blocked = SUBAGENT_PERMISSION_SETS[SubagentPermission(permission_level)]["blocked"]
    executor = AgentExecutor(self.agent_hash, tools, blocked_tools=blocked)
```

**pre_compact_memory_save 引用标准模板**：

```python
# message_compactor.py — pre_compact 需要写文件
from services.agent_executor import SUBAGENT_PERMISSION_SETS, SubagentPermission

PRE_COMPACT_BLOCKED = SUBAGENT_PERMISSION_SETS[SubagentPermission.STANDARD]["blocked"]
executor = AgentExecutor(agent_hash, tools, blocked_tools=PRE_COMPACT_BLOCKED)
```

**调用链示例**：

```
主Agent调用：
  "帮我改代码" → spawn_subagent(permission_level="standard")
  "总结文章"   → spawn_subagent(permission_level="readonly")  ← 默认
  "部署服务"   → spawn_subagent(permission_level="full", task="...")

pre_compact：
  直接在代码里引用 SubagentPermission.STANDARD
```

**安全考量**：
- 默认 `readonly`（最严格），主Agent必须**显式提升权限**
- 权限递增，不能越级（readonly→standard→full 单向）
- 审计时可追溯：ChatHistory 的 `meta` 记录子Agent的权限级别
```

---

### 24. 四审修正（2026-05-31 reaudit-4 补充）

#### 24.1 §23 补充 spawn_subagent 完整对接路径（HIGH）

`permission_level` 参数从 spawn_subagent 工具到 AgentExecutor 构造的完整链路：

```python
# services/tools/ai_tools.py — spawn_subagent 工具
def spawn_subagent(
    self,
    task: str,
    permission_level: str = "readonly",  # 新增参数
    ...
):
    # ... 原有逻辑 ...
    
    # 根据权限级别选择 blocked 列表
    from services.agent_executor import SUBAGENT_PERMISSION_SETS, SubagentPermission
    perm = SubagentPermission(permission_level)
    blocked = SUBAGENT_PERMISSION_SETS[perm]["blocked"]
    
    subagent_tools = AgentToolsService(self.agent_hash)
    executor = AgentExecutor(
        self.agent_hash,
        subagent_tools,
        blocked_tools=blocked,  # 不再硬编码 SUBAGENT_BLOCKED_TOOLS
    )
```

`SUBAGENT_BLOCKED_TOOLS` 常量退役，所有引用改为 `SUBGENT_PERMISSION_SETS[SubagentPermission.READONLY]`。

#### 24.2 §22.1 补充 `user_id` fallback 移除说明（HIGH）

新签名将 `agent_hash` 从可选改为必需。需确认所有调用方正确传参：

```bash
# 搜索所有 ChatService( 调用，检查是否传了 user_id=
grep -rn "ChatService(" /home/lch/Projects/FeClaw/ --include="*.py"
```

如果发现 `ChatService(user_id=...)` 调用，改为 `ChatService(agent_hash=..., user_id=...)` 或通过 AgentProfile 查找 hash。

#### 24.3 §22.1 `_load_history()` limit 说明（MEDIUM）

当前代码 limit 40（`MAX_HISTORY_MESSAGES * 2`），设计上是为了给压缩前的消息留余量。新架构保持此行为，limit 统一为 `MAX_HISTORY_MESSAGES * 2 = 40`：

```python
def _load_history(self):
    return query.order_by(ChatHistory.created_at.asc())\
                .limit(MAX_HISTORY_MESSAGES * 2).all()
```

#### 24.4 §3 `chat()` 签名同步到 ChatInput（MEDIUM）

§3 作为 pre_hook 入口节，签名应反映最新设计：

```python
# §3 revised — 统一到 ChatInput
async def chat(
    self,
    user_input: Optional[str] = None,   # 兼容旧签名
    input: Optional[ChatInput] = None,   # 新签名
    image_url: Optional[str] = None,     # 旧签名兼容
):
    actual = input or ChatInput.from_legacy(user_input, image_url)
    
    # ① 前置钩子
    if self._pre_process_hook:
        result = await self._pre_process_hook(self.channel, actual.meta, actual.text)
        ...
    
    # ② 正常流程
```

#### 24.5 §12/§17 原始代码引用同步（MEDIUM）

各节作为"参考入口"存在，但其原始示例代码已被 §21 修正覆盖。在 §12/§17 开头加标注：

```
⚠️ 本节原始代码存在错误（详见 §21 修正）。
```

#### 24.6 SubagentPermission 定义位置（LOW）

`SubagentPermission` 枚举和 `SUBAGENT_PERMISSION_SETS` 定义在 `services/agent_executor.py`，与原有的 `SUBAGENT_BLOCKED_TOOLS` 同级。

---

### 25. 移除 `MAX_HISTORY_MESSAGES` 硬编码限制（上下文完整性）

**问题**：`ChatService._load_history()` 加载历史时限制 `MAX_HISTORY_MESSAGES * 2 = 40` 条。但已存在成熟的压缩管道（`AgentExecutor._compact_context()` / `MessageCompactor`），硬编码截断会导致上下文丢失。

**修复**：移除 `MAX_HISTORY_MESSAGES` 的 limit，加载完整会话上下文，由压缩管道处理溢出：

```python
# 旧 — 粗暴截断
MAX_HISTORY_MESSAGES = 20

async def _load_history(self):
    records = db.query(...).limit(MAX_HISTORY_MESSAGES * 2).all()

# 新 — 加载全部，压缩兜底
async def _load_history(self):
    records = db.query(ChatHistory).filter(
        ChatHistory.user_id == int(self.user_id),
        ChatHistory.agent_hash == self.agent_hash,
        ChatHistory.channel == self.channel,
        ChatHistory.session_id == self.session_id
    )
    if self.session_reset_at:
        records = records.filter(ChatHistory.created_at > self.session_reset_at)
    records = records.order_by(ChatHistory.created_at.asc()).all()  # ← 无 limit
    
    self.context.history = [
        {"role": r.role, "content": r.content}
        for r in records
    ]
    
    # 后续在 AgentExecutor._build_messages() 中：
    # 1. 组装所有消息
    # 2. 计算 tokens
    # 3. 超出 CONTEXT_LIMIT=110K → 压缩
```

**注意**：`_build_messages()` 中已有的 `history[-40:]` 截断也需要移除（`chat_service.py:568`）。
```
