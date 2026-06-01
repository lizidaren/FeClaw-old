# 后置钩子三项服务审计报告

**日期**: 2026-06-01
**范围**: `services/user_profile_service.py`, `services/session_memory_service.py`, `services/reflection_service.py` 及其工具文件、`chat_service.py` 中的集成点

## 总览

| 级别 | 数量 | 要点 |
|------|------|------|
| 阻断 | 2 | pending_correction 实例隔离、reflection_write 不可执行 |
| 重要 | 3 | 标题解析边界、代码重复、Unicode 关键词 |
| 建议 | 3 | 匹配过于宽松、内存增长、未自动消费 |

---

## 一、阻断级缺陷

### 1. `pending_correction` 存储在不同实例上，Reflection 修正永远无法生效

**涉及文件**: `chat_service.py:551`, `chat_service.py:747`, `session_memory_service.py:94,370`

**问题链**:

```
消息 N 处理完毕
  └─ asyncio.create_task(_maybe_extract_session_memory())
       └─ svc = SessionMemoryService(agent_hash)  ← 实例 A
       └─ svc.extract() → _run_reflection()
            └─ self.pending_correction = {...}     ← 写在实例 A 上
       └─ 函数返回，实例 A 被 GC                    ← 数据丢失！

消息 N+1 到达
  └─ _inject_corrections(messages)
       └─ svc = SessionMemoryService(agent_hash)  ← 实例 B（全新！）
       └─ svc.pending_correction                  ← 永远是 None
       └─ return messages  （未注入修正提示）
```

`_inject_corrections` 和 `_maybe_extract_session_memory` 各自创建了独立的 `SessionMemoryService` 实例，`pending_correction` 是实例属性而非共享状态。修正提示写入实例 A，实例 B 永远读不到。

**修复方向**: 将 `pending_correction` 作为 ChatService 实例属性存储（如 `self._pending_correction`），在 `_inject_corrections` 中直接读取 `self._pending_correction`，在 `_maybe_extract_session_memory` 成功后写回。同时需要处理跨进程/跨请求的持久化问题（ChatService 实例本身也是按请求创建的），建议持久化到 VFS `reflection.md` 文件中，由 `build_system_prompt` 读取注入。

### 2. `reflection_write` 工具在 schema 中暴露但不可执行

**涉及文件**: `reflection_service.py:116-121`, `reflection_tools.py:41-58`

```python
# reflection_service.py check_session_memory 的工具执行循环
if func_name == "reflection_web_search":
    query = args.get("query", "")
    result_str = await execute_reflection_web_search(query)
    tool_results.append((tc, func_name, f"## 搜索结果：{query}\n{result_str[:3000]}"))
else:
    tool_results.append((tc, func_name, f"未知工具: {func_name}"))
    #                                            ↑ reflection_write 落在这里
```

`REFLECTION_TOOL_SCHEMAS` 同时包含 `reflection_web_search` 和 `reflection_write`，但 `check_session_memory` 的 tool execution loop 只处理 `reflection_web_search`。LLM 调用 `reflection_write` 时收到 `"未知工具: reflection_write"`，无法完成写入操作。

**修复方向**: 二选一：
- 如果设计意图是 LLM 直接输出 JSON（当前流程），应从 `REFLECTION_TOOL_SCHEMAS` 中移除 `reflection_write`
- 如果要支持 `reflection_write` 工具路径，需在 execution loop 中添加对 `reflection_write` 的处理

---

## 二、重要问题

### 3. `build_injection` 解析逻辑：`###` 级子标题可能提前终止学习画像节解析（实际影响低）

**涉及文件**: `user_profile_service.py:428-448`

```python
if in_learning and stripped.startswith('#') and not stripped.startswith('####'):
    in_learning = False  # ← 遇到 ### 自适应建议 也会终止！
```

`### 自适应建议` 匹配 `startswith('#') and not startswith('####')`，导致学习画像节解析提前终止。不过后面有一个独立的 `in_adaptive` 循环重新扫描全文来捕获 `### 自适应建议`，所以实际不会丢失数据。但逻辑冗余且脆弱——如果未来调整了标题层级，两个循环可能不一致。

**建议修复**: 将 `in_learning = False` 的条件改为只匹配 `## ` 或 `# ` 级别的标题（即 `startswith('## ') and not startswith('### ')` 或 `startswith('# ') `），让 `###` 级别子标题保持在学习画像节内。

### 4. `_format_conversation` 三份完全重复

**涉及文件**:
- `user_profile_service.py:359-387`
- `session_memory_service.py:298-329`
- `reflection_service.py:31-59`

三个文件包含逐字相同的 `_format_conversation` 方法。不同之处仅在于 role 显示名称（`用户`/`学生`、`助手`/`AI`）。任何修改需要同时改三处，容易不一致。

### 5. 关键词匹配使用 Unicode 省略号 `…`，无法匹配真实输入

**涉及文件**: `user_profile_service.py:41`

```python
"interest": ["我最喜欢", "我对…感兴趣", "我想学"],
#                         ↑ U+2026 HORIZONTAL ELLIPSIS
```

用户在微信/Web 输入的是 `...`（三个 ASCII 句点），不是 `…`（单个 Unicode 字符）。此关键词永远不会匹配到真实用户输入。

---

## 三、一般建议

### 6. `pending_correction` 注入匹配过于宽松

**涉及文件**: `chat_service.py:567`

```python
if ct in ui_lower or ui_lower in ct:
```

如果 topic 是 `"力"`，用户说 `"我努力了"` 也会匹配到。短 topic 字符串容易产生误报。

**建议**: 至少要求 topic 长度 > 2 或使用词边界匹配。

### 7. `_extraction_counts` 模块级字典内存增长

**涉及文件**: `session_memory_service.py:85`

```python
_extraction_counts: Dict[str, int] = {}
```

按 agent_hash 分组的计数器，在长期运行的服务中持续增长且从不清理。agent_hash 空间有限（4 字符 hex，最多 65536 个条目），实际影响较小，但属于资源泄漏。

### 8. `session_memory.md` 提取后 Agent 未自动消费（已知问题）

**涉及文件**: `chat_service.py:380-382`

```python
if self._session_memory_initialized or settings.SESSION_MEMORY_ENABLED:
    parts.append("...如需了解会话上下文，请使用 file_read 读取...")
```

这是 `/home/lch/Projects/FirstEntranceDocs/` 中已记录的已知问题。`session_memory.md` 被后台提取并写入 VFS，但 Agent 的主提示词只是**建议** Agent 去读取。Agent 需要主动调用 `file_read` 工具才能访问，在大多数对话中不会触发。

---

## 四、服务架构概览

```
chat_service.chat() 完成后：
  ├── ⑨ asyncio.create_task(_maybe_extract_session_memory())
  │     ├── SessionMemoryService.should_extract()  阈值判断
  │     ├── SessionMemoryService.extract()         触发提取（LLM 调用）
  │     │     └── 写入 session_memory.md (VFS)
  │     ├── _run_reflection()                      异步事实核查
  │     │     └── ReflectionService.check_session_memory()
  │     │           └── LLM + web_search → 输出 JSON
  │     └── maybe_distill_to_longterm()            每 5 次提取蒸馏到 memory.md
  │
  ├── ⑩ asyncio.create_task(_maybe_extract_user_profile())
  │     ├── UserProfileService.should_extract()    阈值判断
  │     └── UserProfileService.extract()           触发提取（LLM 调用）
  │           └── 写入 USER.md (VFS)
  │
  └── build_system_prompt() (下一轮对话)
        ├── 注入 UserProfile injection 到 SR
        └── (缺失) Reflection correction injection
```

## 五、核心结论

**Reflection 修正注入链路完全断裂** — 修正结果写入即丢弃，永远不会到达 Agent 的提示词。

**Session Memory 和 User Profile 服务**本身设计合理、代码质量良好（唯一的问题是 `_format_conversation` 重复），提取阈值和冷却期策略恰当，工具权限隔离正确。

**Reflection 子系统**需要从三个层面修复：
1. **存储模型**: `pending_correction` 从实例属性改为 ChatService 属性或 VFS 持久化
2. **工具执行**: `reflection_write` 要么可执行，要么从 schema 中移除
3. **注入机制**: `build_system_prompt` 中读取并注入 reflection.md 内容
