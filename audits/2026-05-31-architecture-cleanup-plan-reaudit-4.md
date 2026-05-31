# 架构清理计划 v1（更新版 §22-23）— 四审报告

审计日期：2026-05-31

## 范围

对 `architecture_cleanup_plan.md` v1 新增 §22（三审修正）和 §23（Subagent 权限体系）的批判性审查。

---

## 逐节验证

### §22.1 ChatService.__init__ 统一签名

**正确的部分**：
- `since` → `session_reset_at` 命名更清晰
- `_load_history()` 改为无参数，消除与实例属性的命名冲突
- 集中展示完整签名，结束碎片化

**问题**：

#### A) 移除了 `user_id` fallback 但未记录（HIGH）

当前代码（`chat_service.py:82`）：
```python
def __init__(self, agent_hash: str = None, user_id: str = None, channel: str = "api"):
    if agent_hash:
        ...
    elif user_id:
        # 向后兼容：从用户获取活跃 Agent
```

§22.1 新签名移除了 `user_id` 参数和整个 fallback 分支：
```python
def __init__(self, agent_hash: str, channel: str, ...):
```

`agent_hash` 也从可选（`= None`）变为必需。这会影响所有当前用 `ChatService(user_id=...)` 的调用方。

**需要确认的影响范围**：搜索所有 `ChatService(user_id=` 调用。

#### B) `_load_history()` limit 从 40 降到 20 未说明（MEDIUM）

| 版本 | limit |
|------|-------|
| 当前代码 `chat_service.py:461` | `MAX_HISTORY_MESSAGES * 2 = 40` |
| §15 方案 | `limit(40)` 硬编码 |
| §22.1 方案 | `MAX_HISTORY_MESSAGES` (= 20) |

从 40 条降到 20 条，对话历史减半。如果是有意的（节省 token），应在方案中说明理由。

---

### §22.2 create_reminder() 指引

已验证正确。`create_reminder()` 第 460/472 行已写入 `agent_hash` 和 `channel`。问题在调用方。

---

### §22.3-§22.6

已验证正确，无新问题。

---

### §23 Subagent 权限体系

**设计评价**：方向正确，`SubagentPermission` 枚举 + `SUBAGENT_PERMISSION_SETS` 的设计清晰。

**问题**：

#### A) 与现有 spawn_subagent 的对接路径不完整（HIGH）

当前 `spawn_subagent` 中硬编码了 `SUBAGENT_BLOCKED_TOOLS`（`ai_tools.py:524`）：
```python
executor = AgentExecutor(
    self.agent_hash,
    subagent_tools,
    blocked_tools=SUBAGENT_BLOCKED_TOOLS,  # 硬编码
)
```

方案 §23 提出添加 `permission_level` 参数，但没有说明：
1. `SUBAGENT_BLOCKED_TOOLS` 常量是删除还是保留向后兼容
2. 旧调用方（LLM 生成的工具调用）不传 `permission_level` 时的行为
3. `permission_level` 参数如何映射到现有的 `blocked_tools` 机制

**建议补充**：
```python
def spawn_subagent(self, ..., permission_level: str = "readonly"):
    ...
    perm = SubagentPermission(permission_level)
    blocked = SUBAGENT_PERMISSION_SETS[perm]["blocked"]
    executor = AgentExecutor(self.agent_hash, subagent_tools, blocked_tools=blocked)
```

#### B) 权限级别的存储位置未指定（MEDIUM）

方案提到 "ChatHistory 的 `meta` 记录子Agent的权限级别"，但没有展示具体实现。是在 `_save_conversation()` 时写入，还是作为 `spawn_subagent` 工具调用结果的一部分？

#### C) `SubagentPermission` 和 `SUBAGENT_PERMISSION_SETS` 应放在哪里？（LOW）

方案未说明这些定义应放在哪个文件。合理位置是 `agent_executor.py`（与 `SUBAGENT_BLOCKED_TOOLS` 同文件），但需要明确。

---

## 跨章节一致性问题

### §21.8 的 `self.session_id` 在闭包中不可用（HIGH）

**位置**：方案 §21.8 第 892-910 行

```python
async def wechat_dedup_hook(channel, meta, user_input):
    ...
    existing = db.query(ChatHistory).filter(
        ChatHistory.session_id == self.session_id,  # ← self 是谁？
        ...
    )
```

`wechat_dedup_hook` 是一个独立的 `async def` 函数，签名是 `(channel, meta, user_input)` —— 没有 `self`。这个函数不是 ChatService 的方法。

对比 §4 的 `build_wechat_dedup_hook()`：使用 `ChatHistory.channel == "wechat"` 硬编码，不依赖 `self`。

**修复方式**（二选一）：
1. 在 §21.8 中改为 `chat_service.session_id` 通过闭包捕获
2. 使用 `ChatHistory.channel == "wechat"` 简化查询（因为 WeChat 去重 hook 天然只处理 wechat 渠道）

推荐方式 2——`session_id` 查询是多余的，因为 `channel == "wechat"` 已经隔离了 WeChat 消息。

### §3 `chat()` 签名与 §18 `ChatInput` 仍未同步（MEDIUM）

| 章节 | 签名 |
|------|------|
| §3 line 69 | `chat(self, user_input, meta=None)` |
| §18 line 637-643 | `chat(self, user_input=None, input=None, image_url=None, skip_history=False)` |

§3 仍显示的是旧的简化签名（字符串 `user_input`），而 §18 已经是 `ChatInput` 过渡策略。两个入口节不一致。

### §12/§17 原始示例代码未向后同步（MEDIUM）

| 章节 | 问题 | 已在何处修正 |
|------|------|------------|
| §4 line 107 | 使用 `.astext` | ✅ 已修正为 `func.json_extract()` |
| §12 line 437 | `ALTER TABLE ADD COLUMN` 可能失败 | §21.2 有 Python 检查 |
| §17 line 610-617 | SQL 类型不匹配 | §21.1 有 CAST 修正 |

§4 已修正，§12 和 §17 的原始代码**仍保留在章节正文中**，未同步更新。开发者按顺序阅读时先看到错误版本。

### 文件末尾格式问题（LOW）

第 1141-1142 行有重复的结束符：
```
```
```
```

---

## 汇总

| # | 问题 | 章节 | 严重性 |
|---|------|------|--------|
| 1 | `self.session_id` 在 standalone 闭包中不可用 | §21.8 | HIGH |
| 2 | §23 权限体系缺少与现有 spawn_subagent 的对接细节 | §23 | HIGH |
| 3 | §22.1 移除 `user_id` fallback 未说明影响 | §22.1 | HIGH |
| 4 | `_load_history()` limit 从 40→20 未解释 | §22.1 | MEDIUM |
| 5 | §3 `chat()` 签名与 §18 `ChatInput` 不一致 | §3/§18 | MEDIUM |
| 6 | §12/§17 原始示例未同步修正 | §12/§17 | MEDIUM |
| 7 | §23 权限级别存储位置未展开 | §23 | MEDIUM |
| 8 | `SubagentPermission` 定义文件未指定 | §23 | LOW |
| 9 | 文件末尾重复 ``` | EOF | LOW |

## 修缮趋势

| 审计轮次 | CRITICAL | HIGH | MEDIUM | LOW |
|----------|----------|------|--------|-----|
| 一审 | 3 | 4 | 5 | 3 |
| 二审 | 3 | 4 | 5 | 2 |
| 三审 | 2 | 2 | 3 | 3 |
| 四审 | 0 | 3 | 4 | 2 |

CRITICAL 首次清零。HIGH 问题集中在新增功能（§23 权限体系）和跨章节一致性（闭包中的 `self`、ChatInput 同步、user_id 移除）。

## 关键建议

1. **修复 §21.8 的 `self.session_id`** — 闭包无 `self`，改用 `channel == "wechat"` 或闭包捕获
2. **§23 补充 `permission_level` 如何传入 `AgentExecutor` 的具体代码路径** — 从 spawn_subagent 工具定义到 AgentExecutor 构造
3. **检查所有 `ChatService(user_id=...)` 调用方** — 确保不会有静默崩溃
4. **§3 同步到 `ChatInput`** — 作为 pre_hook 机制的入口节，签名应反映最新设计
