# FeClaw 架构清理计划 v2（可执行版）

## 目标
1. 删除 AgentService（纯透传层）
2. ChatService 统一所有渠道的对话生命周期
3. 统一历史存储为 ChatHistory（淘汰 WeChatMessage）
4. 前置钩子(pre_hook)机制替代协议层去重

## 目标架构

```
                           ┌──────────────────────┐
                           │     ChatService       │
    ChatInput(text,        │                      │
     attachments, meta)    │  pre_hook → SR → 4D  │
      ──────────────────►  │  → Executor → 保存    │
          ─────────►       │  → 后置钩子           │
                           └──────────┬───────────┘
                                      │
                                   ChatEvent 流
                                      │
                         ┌────────────┴────────────┐
                         │                         │
                 WebChannelService        WeChatChannelService
                  SSE ↔ ChatEvent         iLink ↔ ChatEvent
                         │                         │
                    Web 前端                 微信客户端
```

**渠道层**只做协议翻译。**不做**：AI 预处理、历史管理、后置钩子。
**ChatService** 统筹全生命周期，与渠道无关。

---

## Phase 0 — 预备工作（不影响现有功能）

### Step 0.1: VFSMediaService（附件存储服务）

**文件**: `services/vfs_media_service.py` (新增)

```python
class VFSMediaService:
    """附件存储服务（含哈希去重）"""
    
    DEDUP_DIR = "/uploads/dedup/"  # 只读保护目录，Agent 工具不可操作
    
    async def save_attachment(self, agent_hash, raw_data, mime_type) -> str:
        """保存附件到 VFS，返回 vfs:// 路径（SHA256 哈希去重）"""
        file_hash = hashlib.sha256(raw_data).hexdigest()
        # 复用已有 ImageDedupService 的逻辑
        from services.vfs_image_dedup import ImageDedupService
        dedup = ImageDedupService()
        existing = dedup.find_duplicate(raw_data)
        if existing:
            return existing
        return await self._save_new(agent_hash, raw_data, file_hash, mime_type)
    
    def is_protected_path(self, path: str) -> bool:
        """去重目录标记为只读"""
        return path.startswith(self.DEDUP_DIR)
```

**引用**: `services/vfs_image_dedup.py`（已有 502 行，扩展而非新建）

---

## Phase 1 — DB 迁移（零破坏）

### Step 1.1: ChatHistory 加列

**文件**: `models/database.py` — ChatHistory 模型加 4 列：

```python
class ChatHistory(Base):
    """AI对话记录表（按 Agent 隔离）"""
    ...
    channel = Column(String(16), nullable=True, default=None)
    session_id = Column(String(32), nullable=True, index=True)  # wechat_main / web_sess_abc
    attachments = Column(JSON, nullable=True)  # [{type, url, mime_type, description}]
    meta = Column(JSON, nullable=True)         # {wechat_metadata: {msg_id, client_id}, ...} ← 唯一数据源
    
    # wechat_msg_id：从 meta JSON 中提取的 msg_id 冗余列，仅用于 SQLite 下走索引查询去重。
    # 远期迁移到支持 JSON 函数索引的数据库后此列可退役。
    # 数据不存两遍——写入时从 meta 提取，不单独维护。
    wechat_msg_id = Column(String(64), nullable=True, index=True)
```

**迁移脚本**（Python，用 SQLAlchemy inspect 避免重复执行）：

```python
from sqlalchemy import inspect, text
from models.database import SessionLocal

engine = SessionLocal().get_bind()
inspector = inspect(engine)
existing = {c['name'] for c in inspector.get_columns('chat_history')}
additions = {
    'channel': 'VARCHAR(16)', 'session_id': 'VARCHAR(32)',
    'attachments': 'TEXT', 'meta': 'TEXT',
    'wechat_msg_id': 'VARCHAR(64)',
}
with engine.connect() as conn:
    for col, typ in additions.items():
        if col not in existing:
            conn.execute(text(f"ALTER TABLE chat_history ADD COLUMN {col} {typ}"))
    # 索引
    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_chat_history_session ON chat_history(session_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS idx_chat_history_wechat_msg_id ON chat_history(wechat_msg_id)"))
    conn.commit()
```

**重要**: `wechat_msg_id` 是专用索引列，用于去重查询。`meta` JSON 不做核心查询。

### Step 1.2: ChatInput 数据模型

**文件**: `models/chat_input.py` (新增)

```python
class Attachment(BaseModel):
    type: str               # "image" | "file" | "voice" | "video"
    url: str                # VFS 路径
    mime_type: Optional[str]
    description: Optional[str]  # 4D 预识别回填

class ChatInput(BaseModel):
    text: str
    attachments: List[Attachment] = []
    meta: Dict = {}
```

### Step 1.3: ScheduledTask 旧数据迁移

```sql
-- 修复类型不匹配：scheduled_tasks.user_id(VARCHAR) vs wechat_bindings.user_id(INTEGER)
UPDATE scheduled_tasks SET agent_hash = (
    SELECT wb.agent_hash FROM wechat_bindings wb
    WHERE CAST(wb.user_id AS TEXT) = scheduled_tasks.user_id LIMIT 1
) WHERE agent_hash = '' OR agent_hash IS NULL;

UPDATE scheduled_tasks SET channel = 'wechat' WHERE channel IS NULL;

-- 清理 autosave 孤儿数据
DELETE FROM conversation_sessions WHERE session_id LIKE 'autosave-%';
```

### Step 1.4: Subagent 权限枚举

**文件**: `services/agent_executor.py` — 新增权限体系，替换 `SUBAGENT_BLOCKED_TOOLS`：

```python
from enum import Enum

class SubagentPermission(str, Enum):
    READONLY = "readonly"   # 默认：搜索/读取/总结
    STANDARD = "standard"   # 可读写文件
    FULL     = "full"       # 可执行命令、递归

SUBAGENT_PERMISSION_SETS = {
    SubagentPermission.READONLY: {
        "blocked": [
            "spawn_subagent", "end_conversation", "create_cron_job",
            "schedule_reminder", "file_write", "file_delete",
            "file_append", "edit", "bash", "python_background",
        ]
    },
    SubagentPermission.STANDARD: {
        "blocked": [
            "spawn_subagent", "end_conversation", "create_cron_job",
            "schedule_reminder", "bash", "python_background",
        ]
    },
    SubagentPermission.FULL: {
        "blocked": ["spawn_subagent", "end_conversation"],
    },
}
```

---

## Phase 2 — ChatService 重构（行为不变）

### Step 2.1: ChatService.__init__ 新签名

**文件**: `services/chat_service.py`

```python
class ChatService:
    def __init__(
        self,
        agent_hash: str,                        # 必需（不再可选）
        channel: str,                           # "web" | "wechat" | "feishu"
        session_id: Optional[str] = None,       # "wechat_main" | "web_sess_abc"
        session_reset_at: Optional[datetime] = None,  # WeChat 新会话切割
        pre_process_hook: Optional[Callable] = None,  # 前置钩子
    ):
        self.agent_hash = agent_hash
        self.channel = channel
        self.session_id = session_id
        self.session_reset_at = session_reset_at
        self.pre_process_hook = pre_process_hook
        
        # 内部组件（代替 AgentService）
        from services.agent_tools_service import AgentToolsService
        from services.agent_executor import AgentExecutor
        self.tools = AgentToolsService(agent_hash)
        self.executor = AgentExecutor(agent_hash, self.tools)
        self.workspace_root = get_agent_workspace_root(agent_hash)
```

**检查所有调用方**：
```bash
grep -rn "ChatService(" /home/lch/Projects/FeClaw/ --include="*.py" | grep -v ".pyc"
```
任何传 `user_id=` 的调用改为 `agent_hash=...`。

### Step 2.2: _load_history() 统一

旧：无参数，40 条限制，无 channel 过滤。
新：通过实例属性查询，200 条限制 + 压缩兜底：

```python
async def _load_history(self):
    query = db.query(ChatHistory).filter(
        ChatHistory.user_id == int(self.user_id),
        ChatHistory.agent_hash == self.agent_hash,
        ChatHistory.channel == self.channel,   # ← 必须加
        ChatHistory.session_id == self.session_id
    )
    if self.session_reset_at:
        query = query.filter(ChatHistory.created_at > self.session_reset_at)
    
    records = query.order_by(ChatHistory.created_at.asc()).limit(200).all()
    # 超出 110K tokens 由 AgentExecutor._compact_context() 压缩兜底
    
    self.context.history = [
        {"role": r.role, "content": r.content}
        for r in records
    ]
```

### Step 2.3: _save_conversation() 统一

```python
def _save_conversation(self, user_input, response, meta=None, attachments=None,
                        user_session_id=None, assistant_session_id=None):
    session_id = user_session_id or self.session_id
    with get_session() as db:
        # wechat_msg_id 从 meta JSON 派生，不单独维护
        _wx_msg_id = None
        if meta and "wechat_metadata" in meta:
            _wx_msg_id = meta["wechat_metadata"].get("msg_id")
        
        user_msg = ChatHistory(
            role="user", content=user_input,
            channel=self.channel, session_id=session_id,
            meta=meta, attachments=attachments,
            wechat_msg_id=_wx_msg_id,  # ← 从 meta 派生，不存两遍数据
        )
        db.add(user_msg)
        assistant_msg = ChatHistory(
            role="assistant", content=response,
            channel=self.channel, session_id=assistant_session_id or session_id,
            meta=meta,
        )
        db.add(assistant_msg)
        db.commit()  # 原子写入，防止孤立 user 消息
```

### Step 2.4: pre_hook 机制

```python
PreProcessResult = Optional[str]  # None=继续, ""=静默终止, "文本"=回复并跳过LLM
PreProcessHook = Callable[[str, Dict, str], Awaitable[PreProcessResult]]

async def chat(self, user_input=None, input=None, image_url=None):
    actual = input or ChatInput(text=user_input or "",
                                attachments=[Attachment(type="image", url=image_url)] if image_url else [],
                                meta={})
    
    # ① 前置钩子
    if self.pre_process_hook:
        result = await self.pre_process_hook(self.channel, actual.meta, actual.text)
        if result is not None:
            if result == "":
                return  # 静默终止
            yield ChatEvent(type=ChatEventType.TEXT, content=result)
            yield ChatEvent(type=ChatEventType.DONE, content=result)
            return
    
    # ② 正常流程（同现有逻辑）
```

旧签名 `chat(user_input, image_url, skip_history)` 保留兼容（自动 wrap 成 ChatInput），发出 deprecation warning。两个发布周期后删除。

### Step 2.5: 微信去重 hook（pre_hook 实例）

```python
# 文件: 挂在 wechat channel 创建 ChatService 时传入
async def wechat_dedup_hook(channel, meta, user_input):
    if channel != "wechat":
        return None
    
    wechat_meta = meta.get("wechat_metadata", {})
    msg_id = wechat_meta.get("msg_id")
    
    with get_session() as db:
        msg_id_match = False
        if msg_id:
            # 走索引列，不自废JSON全表扫描
            existing = db.query(ChatHistory).filter(
                ChatHistory.channel == "wechat",
                ChatHistory.wechat_msg_id == msg_id  # ← 索引列
            ).first()
            msg_id_match = existing is not None
        
        # AND 逻辑：只有 msg_id 匹配 AND 文本匹配，才视为重复
        recent = db.query(ChatHistory).filter(
            ChatHistory.channel == "wechat",
            ChatHistory.role == "user"
        ).order_by(ChatHistory.created_at.desc()).first()
        text_match = recent and recent.content == user_input
        
        if msg_id_match and text_match:
            return ""  # 静默终止：真重复
        
        if msg_id_match and not text_match:
            logger.warning(f"[WeChat] msg_id collision: {msg_id} but text differs")
        
        return None
```

---

## Phase 3 — WeChat 迁移（双写 + 双读）

### Step 3.1: 双写 — WeChat 同时写入 WeChatMessage + ChatHistory

在 `routers/wechat.py` 的 `stream_ai_service()/后置钩子` 处，回复完成后调用 `chat_service._save_conversation(meta=...)`：

```python
# stream_ai_service 末尾
chat_service._save_conversation(
    user_input, full_response,
    meta={"wechat_metadata": {"msg_id": msg_id, "client_id": client_id}},
    attachments=[...] if image_url else None,
)
```

**同时移除** `wechat_service._send_single_message()` 中的 `_save_message(direction="sent")`（line 1346）。
消息存储职责从协议层上提到 ChatService。

写入顺序：先 ChatHistory（新源），后 WeChatMessage（旧源）——ChatHistory 失败时有日志告警。

### Step 3.2: 历史加载迁移 — ChatService 为第一源，fallback WeChatMessage

WeChat 渠道创建 ChatService 时传入 `session_id="wechat_main"` 和 `session_reset_at`：

```python
# 替代 routers/wechat.py 中 120 行历史加载逻辑
binding = db.query(WeChatBinding).filter(...).first()
chat_service = ChatService(
    agent_hash=agent_hash,
    channel="wechat",
    session_id="wechat_main",
    session_reset_at=binding.session_reset_at,
    pre_process_hook=wechat_dedup_hook,
)
```

ChatService._load_history() 查 ChatHistory。如果空（过渡期早期数据不足），fallback 到 WeChatMessage 读取。

删除 `routers/wechat.py` 中的历史加载代码（~120 行）。

### Step 3.3: 去重迁移 — 查 wechat_msg_id 索引列（过渡期双保险）

过渡期内：WeChatMessage.msg_id 旧去重 + ChatHistory.wechat_msg_id 新去重同时运行。
过渡期后：仅保留 ChatHistory.wechat_msg_id 索引查询。

### Step 3.4: end_conversation 改为软标记

`session_tools.py` 中的 `end_conversation` 工具不再 DELETE ChatHistory，改为：

```python
# end_conversation 流程
binding.session_reset_at = datetime.utcnow()  # 写切割线
# 不删除 ChatHistory
# 仅保留 DELETE WeChatMessage（过渡期兼容）
```

`_load_history()` 自动通过 `self.session_reset_at` 过滤掉旧消息。

### Step 3.5: 弃置 resume 功能 + 清理

删除 `routers/wechat.py` 中的：
- `_auto_save_current_session()` 函数
- `_find_last_conversation()` 函数（如有）
- `resume:` 命令的处理分支
- 关联的 ConversationSession 读取逻辑

---

## Phase 4 — 删除 AgentService

### Step 4.1: 搜索所有引用，确保无遗漏

```bash
grep -rn "AgentService\|agent\.chat\|agent\.chat_with_tools" /home/lch/Projects/FeClaw/ --include="*.py" | grep -v __pycache__
```

### Step 4.2: 修复 message_compactor.py

```python
# 文件: services/message_compactor.py:669
# pre_compact 场景：需要写文件保存上下文
from services.agent_executor import AgentExecutor, SUBAGENT_PERMISSION_SETS, SubagentPermission

PRE_COMPACT_BLOCKED = SUBAGENT_PERMISSION_SETS[SubagentPermission.STANDARD]["blocked"]
executor = AgentExecutor(agent_hash, tools, blocked_tools=PRE_COMPACT_BLOCKED)
async for step in executor.chat_with_tools(messages):
    ...
```

### Step 4.3: 修复 scheduler_service.py（两处）

**位置 A** — `execute_task_tool_flow`: 改为 `execute_scheduled_task(task: ScheduledTask)`：

```python
async def execute_scheduled_task(task: ScheduledTask):
    chat_service = ChatService(
        agent_hash=task.agent_hash,
        channel=task.channel or "wechat",
        session_id="wechat_main",
    )
    response = ""
    async for event in chat_service.chat(ChatInput(text=task.content)):
        if event.type == ChatEventType.TEXT:
            response += event.content
        elif event.type == ChatEventType.DONE:
            break
```

**位置 B** — `generate_reminder_content_async`: 改为接受 `Union[ScheduledTask, dict]`：

```python
async def generate_reminder_content(task_or_dict):
    if isinstance(task_or_dict, dict):
        agent_hash = task_or_dict.get("agent_hash") or ""
        channel = task_or_dict.get("channel") or "wechat"
        content = task_or_dict.get("content", "")
    else:
        agent_hash = task_or_dict.agent_hash
        channel = task_or_dict.channel or "wechat"
        content = task_or_dict.content
    ...
```

**追踪调度入口**：`scheduler_service.py:114` 的 APScheduler 调度 `_execute_scheduled_task`，确认内部适配新签名。

### Step 4.4: 确认所有工具调用方传入 agent_hash + channel

检查工具层（`services/tools/scheduler_tools.py`）：
- `schedule_reminder()` → 是否传了 `agent_hash` 和 `channel`？
- `create_cron_job()` → 同上

### Step 4.5: 删除 AgentService

```bash
rm services/agent_service.py
```

删除文件后，更新 `services/__init__.py` 中的导出。

---

## Phase 5 — 命名统一 + 清理

### Step 5.1: 重命名 FeClawChatService → WebChannelService

```bash
mv services/feclaw_chat_service.py services/web_channel_service.py
```

类名 `FeClawChatService` → `WebChannelService`。瘦身：移除图片预识别（交给 ChatService）、移除后置钩子（交给 ChatService）。

### Step 5.2: 拆出 WeChatChannelService

从 `routers/wechat.py` 中提取 `stream_ai_service` 的展示渲染逻辑到新文件 `services/wechat_channel_service.py`。
保留：buffer 限流、typing 刷新、10 条微信消息上限。

### Step 5.3: VFS 查看接口（历史图片展示）

**文件**: `routers/vfs_view.py` (新增)

```python
@router.get("/api/v0.2/vfs/view")
async def view_vfs_file(path: str, user_id: int = Depends(get_current_user)):
    import os
    sanitized = os.path.normpath(path).lstrip('/')
    if '..' in sanitized or sanitized.startswith('..'):
        raise HTTPException(400, "Invalid path")
    user_root = os.path.join(settings.VFS_ROOT, str(user_id))
    full_path = os.path.join(user_root, sanitized)
    if not full_path.startswith(user_root):
        raise HTTPException(403, "Path traversal denied")
    return FileResponse(full_path, media_type=guess_type(path)[0] or 'application/octet-stream')
```

### Step 5.4: 后置钩子统一 + session memory bug 修复

移除 `FeClawChatService` 和 `routers/wechat.py` 中的后置钩子。
仅保留 `ChatService.chat()` 内的三个后置钩子（session memory、user profile、reflection）。
在重构窗口期内修复 `session_memory.md 被提取但从未被消费` 的已知 bug。

---

## 执行依赖图

```
Phase 0（新增）
  ├── 0.1 VFSMediaService ─────────── 可独立完成
  │
Phase 1（DB + 模型）
  ├── 1.1 ChatHistory 加列 ────────── 所有 Phase 的依赖
  ├── 1.2 ChatInput 模型 ──────────── Phase 2 的依赖
  ├── 1.3 ScheduledTask 迁移 ──────── Phase 4.3 的依赖
  └── 1.4 Subagent 枚举 ───────────── Phase 4.2 的依赖
  
Phase 2（ChatService）
  ├── 2.1 __init__ 新签名 ─────────── 需要 1.1
  ├── 2.2 _load_history ───────────── 需要 2.1
  ├── 2.3 _save_conversation ──────── 需要 2.1
  ├── 2.4 pre_hook 机制 ───────────── 需要 2.1
  └── 2.5 wechat_dedup_hook ──────── 需要 2.4

Phase 3（WeChat 迁移）
  ├── 3.1 双写 ────────────────────── 需要 Phase 2
  ├── 3.2 历史加载迁移 ────────────── 需要 2.2
  ├── 3.3 去重迁移 ───────────────── 需要 2.5
  ├── 3.4 end_conversation 软标记 ─── 需要 2.2
  └── 3.5 弃置 resume ────────────── 任何时间

Phase 4（删除 AgentService）
  ├── 4.1 搜索引用 ───────────────── 检查后确认
  ├── 4.2 message_compactor ───────── 需要 1.4
  ├── 4.3 scheduler_service ───────── 需要 1.3
  ├── 4.4 工具调用方检查 ─────────── 需要 4.3
  └── 4.5 删除文件 ───────────────── 需要 4.1-4.4

Phase 5（清理）
  ├── 5.1 重命名 WebChannelService ── Phase 2 之后
  ├── 5.2 拆出 WeChatChannelService ─ Phase 3 之后
  ├── 5.3 VFS 查看接口 ───────────── Phase 0 之后任意时间
  └── 5.4 后置钩子统一+bug修复 ───── Phase 2 之后

安全回滚：每一步独立部署，如回滚只需撤回单个提交。
```

---

## 关键设计决策速查

| 决策 | 选择 | 理由 |
|:----|:-----|:------|
| `wechat_msg_id` 列 vs JSON 查询 | 单独索引列 | 去重要走 B-tree 索引，不要全表扫描 JSON |
| `_load_history` limit | 200 条 | 覆盖绝大多数会话，压缩兜底 |
| `session_id` vs `channel` | 两者并存 | channel=路由决策，session_id=调试方便 |
| `_save_conversation` 写入 | 单事务双行 | 防止孤立 user 消息 |
| 旧 `chat(user_input)` 签名 | 保留兼容 + deprecation | 分阶段迁移，不破坏现有调用方 |
| 去重逻辑 | AND（msg_id 匹配 AND 文本匹配） | 收紧条件，防止微信 server 误重用 msg_id |
| subagent 权限 | 三档（readonly/standard/full） | 最小权限原则，主Agent 显式授权 |
