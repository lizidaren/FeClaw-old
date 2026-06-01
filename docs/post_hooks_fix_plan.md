# 记忆系统闭环修复计划（定稿）

## 最终设计

```
Session Memory 写入 session_memory.md
  ↓
Reflection（全量 1-N 条消息 + 旧 pending_correction 上下文）
  ├── 有错误 → 登记 pending_correction（不写 session_memory.md）
  └── 无错误 → 清除当前 pending（如果有）
       ↓
下一轮 LLM _build_messages():
  → 注入到最新 user prompt 末尾
  → consumed = True
       ↓
     （或进入下一轮 Session Memory 提取）
       ↓
下一轮 Session Memory 提取时：
  → 读旧 session_memory.md
  → 读 pending_correction.short_desc（作为修正参考加入提取 prompt）
  → 主模型在写新摘要时自然包含修正内容
```

### 写入权唯一

| 写入方 | 写什么 | 受保护？ |
|:------|:------|:--------|
| SessionMemory.extract() | session_memory.md | ✅ 唯一写入方 |
| Reflection | pending_correction（内存） | ✅ msg_count 比较 |
| ChatService._build_messages() | 注入 user prompt | ✅ consumed 标记 |

**Reflection 不直接写 session_memory.md**，避免旧结果覆盖新 memory。

### 核心规则

| 规则 | 原因 |
|:----|:-----|
| Reflection 总是全量（1-N 条） | 不是增量 6-10，保证上下文完整 |
| pending 最多 1 条 | 不搞多 topic 合并、不搞 embedding 去重 |
| 新 msg_count > 旧 msg_count 才覆盖 | 更多上下文 = 更准确 |
| 旧（更少消息）完成时不覆盖新（更多消息）| 直接丢弃，不给错误老结论覆盖机会 |
| 无错误时清除 pending | 推翻前一轮的错误发现 |
| Reflection 不写 session_memory.md | 避免写入权竞争 |

---

## Reflection 提示词设计

Reflection 分析时接收两份输入：
1. **新增会话内容**（全量 1-N 条消息）
2. **旧的 pending_correction.short_desc**（如果有）

提示词结构：

```
你正在对 Agent 的回复进行事实核查。

[新增会话内容]
{最近 N 条对话消息}

[前一轮修正提示]（如果有）
系统之前给出过以下修正提示："{previous_short_desc}"
请确认：
a) 本轮对话中用户是否再次讨论了这个 topic？
b) 如果是，Agent 这次的回复是否已经修正了该问题？
c) 如果 Agent 仍然犯了同样的错误，请重新报告该问题
d) 如果 Agent 已经正确回答，或者本轮未涉及该 topic，则忽略

[检查要求]
1. 分析最近 {N} 条消息中 Agent 的所有事实性陈述
2. 对于每个发现的事实错误，输出：
   - short_desc: 一针见血的简短描述（≤50字）
   - topic: 所属话题标签（如"圆周运动"）
   - detail: 详细修正建议（用于未来 memory 参考）
3. 如果未发现任何错误，输出 has_errors: false
4. 如果前一轮修正的问题已被解决，在 checked_clean 中标记该 topic
```

---

## 改动内容

### 1. SessionMemory 末尾挂 Reflection + pending_correction

**文件**: `services/session_memory_service.py`

```python
class SessionMemoryService:
    def __init__(self, agent_hash):
        self._reflection_lock = asyncio.Lock()
        self.pending_correction = None  # {short_desc, topic, msg_count, consumed=False}
    
    async def extract(self, messages):
        old = self._read_memory()
        success = await self._extract_impl(messages, old)
        if success:
            asyncio.create_task(self._run_reflection(messages))
        return success
    
    async def _run_reflection(self, messages):
        if self._reflection_lock.locked():
            return
        async with self._reflection_lock:
            from services.reflection_service import ReflectionService
            svc = ReflectionService(self.agent_hash)
            
            # 传入旧 pending_correction 作为上下文
            previous_correction = self.pending_correction["short_desc"] if self.pending_correction else None
            result = await svc.check_session_memory(messages, previous_correction)
            
            current_count = len(messages)
            # 覆盖策略
            if self.pending_correction and current_count <= self.pending_correction["msg_count"]:
                return  # 上下文不足，不覆盖
            
            if result.get("has_errors"):
                self.pending_correction = {
                    "short_desc": result["short_desc"],
                    "topic": result["topic"],
                    "msg_count": current_count,
                    "consumed": False,
                }
            else:
                # 无错误 → 清除旧 pending（前一轮错误发现被推翻）
                self.pending_correction = None
```

### 2. ReflectionService 新增 check_session_memory()

**文件**: `services/reflection_service.py`

```python
async def check_session_memory(self, messages: list, previous_correction: str = None) -> dict:
    """
    全量会话记忆事实核查。
    
    Args:
        messages: 全量对话消息列表（1-N）
        previous_correction: 上一轮修正提示文本，用于检查是否已解决
    
    Returns:
        {
            "has_errors": True/False,
            "short_desc": "一针见血的简短描述（≤50字）",
            "topic": "话题标签",
            "detail": "详细修正建议",
            "checked_clean": ["已确认修正的 topic"]
        }
    """
    # 1. 构建提示词（注入 previous_correction 上下文）
    prompt = self._build_reflection_prompt(messages, previous_correction)
    
    # 2. 调用 LLM 核查
    result = await self._call_llm_check(prompt)
    
    # 3. 解析结构化输出
    return self._parse_check_result(result)
```

### 3. ChatService 注入 pending_correction

**文件**: `services/chat_service.py`

在 `_build_messages()` 末尾追加：

```python
def _inject_corrections(self, messages):
    from services.session_memory_service import SessionMemoryService
    svc = SessionMemoryService(self.agent_hash)
    
    if not svc.pending_correction or svc.pending_correction["consumed"]:
        return messages
    
    corr = svc.pending_correction
    msgs = list(messages)
    for i in range(len(msgs)-1, -1, -1):
        if msgs[i]["role"] == "user":
            ct = corr["topic"].lower()
            ui = msgs[i]["content"].lower()
            if ct in ui or ui in ct:
                msgs[i]["content"] += f"\n\n[内部提醒] {corr['short_desc']}"
                corr["consumed"] = True
            break
    return msgs
```

### 4. User Profile 修复

**文件**: `services/user_profile_service.py`
```python
MIN_MESSAGES_TO_INIT = 5 → 3
```

**文件**: `services/chat_service.py` `_maybe_extract_user_profile`
```python
# "跳过"日志从 debug 提到 info，便于观察到为什么没触发
```

---

## 执行步骤

```
Phase 6 — 记忆系统闭环

Step 6.1: SessionMemoryService 新增 _run_reflection + pending_correction
Step 6.2: ReflectionService 新增 check_session_memory()（含提示词设计）
Step 6.3: ChatService._inject_corrections()
Step 6.4: User Profile 5→3 + 日志改进
Step 6.5: 后端重启 + 验证

暂不修改的文件:
- reflection_tools.py（Agent 手动工具保留）
- agent_executor.py（不涉及）
- models/database.py（不涉及）
```

## 回退

```bash
cd /home/lch/Projects/FeClaw && git checkout -- services/
```
