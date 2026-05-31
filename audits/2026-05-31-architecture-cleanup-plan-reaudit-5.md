# 架构清理计划 v1 — 五审报告（全局视角）

审计日期：2026-05-31

## 方法论

前四审聚焦于"代码是否匹配方案声称"。五审换一个角度——从项目整体布局出发，审视方案的方向性、完整性和隐蔽的结构风险。

---

## 一、方案的边界漂移（Scope Creep）

### 原目标 ↔ 现状对比

| 原始目标（§开头） | 当前覆盖范围 | 评估 |
|---|---|---|
| 1. 删除 AgentService | §§1, 14, 21.3 | 核心目标，充分覆盖 |
| 2. ChatService 统一渠道 | §§3, 5, 7, 15, 18, 22.1 | 核心目标 |
| 3. 统一历史存储 ChatHistory | §§2, 6, 12, 25 | 核心目标 |
| 4. pre_hook 机制 | §§3, 4, 19, 21.8 | 核心目标 |
| — | §8 Web→微信 UI 模式 | **中远期 UX 变更，非清理** |
| — | §9 ChatInput/Attachment 数据模型 | **新功能设计，非清理** |
| — | §20 VFSMediaService 哈希去重 | **新功能设计，非清理** |
| — | §23 Subagent 权限体系 | **新安全架构，非清理** |
| — | §25 移除历史限制 | **行为变更，非清理** |

**问题**：这个文档从"架构清理计划"演变成了"FeClaw 下一代设计文档"。§8（UI模式）、§9（ChatInput）、§20（附件去重）、§23（权限体系）、§25（无限制历史）都超出了"清理"的范围。

**风险**：
- 执行时间膨胀：一个"清理"任务变成了多个"重新设计"任务
- 风险叠加：每个新设计引入自己的 bug 面，所有风险同时承担
- 审查不充分：§8-9、§20、§23、§25 的审查深度远不如核心 4 目标

**建议**：将文档拆分为两层——
- **Layer 1（本次执行）**：目标 1-4 + §4-7 + §11-17 + §21-22（清理和修正）
- **Layer 2（设计文档）**：§8-9、§20、§23、§25（下一代功能）

---

## 二、方案与现有基础设施的重复/冲突

### 2.1 §20 VFSMediaService 与已有 `vfs_image_dedup.py` 功能重叠

**已有服务**：`services/vfs_image_dedup.py`（502 行）

```python
# 已有 — 与 §20 几乎相同的功能
class ImageDedupService:
    def find_duplicate(self, image_data: bytes) -> Optional[str]:
        """SHA256 hash + 文件大小 去重"""
    def check_duplicate_for_path(self, vfs_path, image_data):
        """cp/mv 操作前去重检查"""
```

该服务已实现：
- SHA256 哈希去重
- 文件大小双重校验
- manifest 清单管理（存储在 COS）
- `find_duplicate()` → 返回已存在的 VFS 路径

方案 §20 提出的 `VFSMediaService.save_attachment()` 与此功能几乎完全重叠，但没有提及或引用这个已有服务。

**建议**：§20 应改为"将 `vfs_image_dedup.py` 扩展到所有附件类型"，而非新建服务。

### 2.2 §11/§21.7 清理逻辑与已有 `agent_cleanup_service.py` 的关系未定义

**已有服务**：`services/agent_cleanup_service.py`

该服务管理 Agent 删除时的资源清理，涉及：
- `ChatHistory`、`ConversationSession`、`WeChatMessage`、`ScheduledTask`
- `WeChatBinding`、`ShareMapping`、`FilePermission`

方案 §11（删除 resume）、§21.7（清理 autosave 孤儿）涉及 ConversationSession 和 WeChatMessage 的清理，但没有提及 `agent_cleanup_service.py`。如果清理逻辑分散在 plan 和已有 service 之间，后续维护者会困惑"清理代码在哪里"。

**建议**：方案中的清理操作（autosave 删除、resume 移除）应指明是放入 `agent_cleanup_service.py` 还是在迁移脚本中一次性执行。

### 2.3 `agent_tools_service.py` 是一个 6 行 re-export shim

```python
# services/agent_tools_service.py — 全文
from services.tools import AgentToolsService, Step, DEFAULT_CONFIG
```

方案中频繁引用 `AgentToolsService`（§1, §21.3, §23, §24.1），但没有提及这个间接层。真正的实现在 `services/tools/` 目录。这本身不是 bug，但方案中多次写 `from services.agent_tools_service import AgentToolsService` 时，开发者应该知道这是一个 re-export。

---

## 三、ChatService 的"上帝类"风险

### 现状

`ChatService` 当前 715 行，职责清晰：
- `__init__` → `chat()` → `build_system_prompt()` → `_load_history()` → `_build_messages()` → `_stream_ai_response()` → `_save_conversation()` → 后置钩子

### 方案后的 ChatService

方案将以下所有功能装入 ChatService：

| 新增职责 | 来源 | 预估行数 |
|---------|------|---------|
| pre_hook 机制 | §3 | +30 |
| ChatInput 双签名兼容 | §18, §24.4 | +40 |
| `_load_history()` channel/session/reset 过滤 | §15, §22.1 | +20 |
| `_save_conversation()` meta/attachments/channel | §2, §6 | +20 |
| 附件预处理（4D 图片识别） | §9 流程图 | +50 |
| SR 路由（input_type 感知） | §9 | +40 |
| `MAX_HISTORY_MESSAGES` 移除（压缩接管） | §25 | ±0（删除代码） |
| **合计** | | **≈+200 行 → ~915 行** |

更关键的是**职责维度**的增加——ChatService 将同时负责：
1. 对话生命周期（现有）
2. 渠道适配逻辑（pre_hook 分发）
3. 输入解析（ChatInput 兼容）
4. 附件预处理（图片识别调度）
5. 智能路由（SR 决策）
6. 上下文窗口管理（压缩触发）

**风险**：ChatService 从"对话引擎"变成"对话操作系统"。§7 的目标架构图正确地将 WebChannelService/WeChatChannelService 画在 ChatService 两侧，但实际上 ChatService 吸收了过多原本属于 ChannelService 的职责。

**建议**：
- 附件预处理（4D 图片识别）放在独立的 `AttachmentProcessor` 中，ChatService 调用它
- SR 路由逻辑保持在 `smart_router.py`，ChatService 只调用 `router.decide(input)`
- 在方案中标注 ChatService 的职责边界

---

## 四、数据流中的静默断裂点

### 4.1 去重的时间窗口问题

当前 WeChat 去重链路：
```
WeChat → _save_message() → 查 WeChatMessage.msg_id → 重复? → return
```

方案后去重链路：
```
WeChat → pre_hook → 查 ChatHistory.meta JSON → 重复? → return ""
```

**关键差异**：当前去重在 `_save_message()` 中，发生在消息写入**之前**。方案的去重在 pre_hook 中，发生在 `chat()` 开始**之前**。这解决了去重问题。

但有一个场景：如果 pre_hook 执行时 ChatHistory 还没有这条消息（因为前一条相同 msg_id 的消息还在 `_save_conversation()` 排队提交），去重可能漏过。

当前的 `_save_message()` 与 WeChatMessage 表在同一个 DB 会话中，写入后立即可查。方案中 pre_hook 和 `_save_conversation()` 不在同一个 DB 会话中，存在微小的竞态窗口。

### 4.2 §25 移除 DB limit 后的内存压力

**当前**：
```
DB: LIMIT 40 → Python: history[-40:] → ~8K tokens → LLM
                               ↓ (超过 110K tokens 时)
                          _compact_context() 压缩
```

**§25 方案**：
```
DB: 无 LIMIT → Python: 全量 history → 可能 数千条 → LLM
                                  ↓ (超过 110K tokens 时)
                             _compact_context() 压缩
```

**问题**：活跃 WeChat 用户可能有数千条消息。加载全部记录的 DB 查询 + Python 对象创建 + JSON 解析的开销在每次对话开始时都会发生。对于 WeChat 这种高频场景（每个用户消息触发一次），这会产生不必要的 DB 负载。

`_compact_context()` 能处理 token 溢出，但它处理的是**内存中的消息列表**——这些消息已经被加载了。真正的问题是 **加载阶段**的开销。

**建议**：保留一个合理的 DB limit（如 200 条），足够覆盖大部分会话但不会加载数千条。`_compact_context()` 作为深层保护仍然有效。

---

## 五、JSON 查询的性能陷阱

### 5.1 `func.json_extract()` 在 WeChat 去重中的全表扫描

方案 §4、§16、§21.8 的去重查询：
```python
db.query(ChatHistory).filter(
    ChatHistory.channel == "wechat",
    func.json_extract(ChatHistory.meta, '$.wechat_metadata.msg_id') == msg_id
).first()
```

SQLite 不支持 JSON 路径的表达式索引。即使 `chat_history` 表有 10 万行，这个查询每次都是全表扫描（先过滤 `channel='wechat'` 再逐行 JSON 解析）。

**当前去重的性能**：`WeChatMessage.msg_id` 是普通列，可以被索引（如果建了索引）。方案将其替换为 JSON 内嵌字段查询，性能会下降。

**对比**：
| | 当前 | 方案后 |
|---|---|---|
| 查询对象 | `WeChatMessage.msg_id` (B-tree index) | `json_extract(ChatHistory.meta, ...)` (全表扫描) |
| 有 channel 过滤 | 否（msg_id 全局唯一） | 是（channel='wechat' 限制扫描范围） |
| 索引支持 | ✅（如果建了） | ❌ SQLite 不支持 JSON 路径索引 |

**缓解**：如果 `channel='wechat'` 能过滤掉大部分行（比如 WeChat 消息只占 10%），全表扫描的影响有限。但如果 ChatHistory 主要是 WeChat 消息，扫描开销显著。

**建议**：在方案中加入性能评估——估算 ChatHistory 表的预期大小和 `channel='wechat'` 的选择性。

---

## 六、执行顺序已失效

原始执行顺序（§5 修订版）：
```
A. ChatHistory 加 meta + channel 列
B. 双写：WeChat → WeChatMessage + ChatHistory
C. 历史加载：ChatHistory，fallback WeChatMessage
D. 去重：ChatHistory.meta + WeChatMessage.msg_id 双保险
E. 删除 AgentService
F. 退役 WeChatMessage
```

这 6 步没有涵盖：
- §9 ChatInput/Attachment 数据模型（应在哪一步引入？）
- §12 session_id 列 + VFS 查看接口
- §23 Subagent 权限体系
- §25 移除历史限制
- §19 微信去重增强
- §8 Web UI 改造
- §7 命名统一（重命名 feclaw_chat_service → web_channel_service）

**建议**：要么将执行顺序更新为涵盖所有步骤，要么将非核心项拆分到 Layer 2（见第一节建议）。

---

## 七、未覆盖的已知问题

来自 `CLAUDE.md`：
> "Session memory service 有已知问题：session_memory.md 被提取但从未被消费，以及存在并发 bug。"

方案的后置钩子（§3 line 80）仍然依赖 `session_memory` 和 `user_profile` 提取。但这些服务有已知 bug。方案的架构清理恰好错过了修复这些 bug 的机会窗口——当 ChatService 重构时，是修复后置钩子问题的最佳时机。

**建议**：在方案中增加一节——"后置钩子修复"，至少标记为 follow-up。

---

## 八、ChatHistory 作为"唯一真相源"的数据完整性

### 8.1 写入路径缺少 `session_id`

方案 §2 的 `_save_conversation()` 示例：
```python
ChatHistory(role="user", content=user_input, channel=self.channel, meta=meta)
```
没有 `session_id`。§22.1 的 `_load_history()` 按 `session_id` 过滤，但 `_save_conversation()` 不写 `session_id`。两者不同步。

### 8.2 `_save_conversation()` 写入两条记录不是原子的

```python
db.add(user_msg)     # ChatHistory role=user
db.add(assistant_msg)  # ChatHistory role=assistant
db.commit()
```

如果 `user_msg` 和 `assistant_msg` 写入之间发生 crash，ChatHistory 中会出现孤立的 user 消息（无对应 assistant 响应）。下一次 `_load_history()` 会加载到不完整的对话。这不影响功能（LLM 仍能处理），但会在数据层面留下脏记录。

**建议**：使用 `db.flush()` + 异常处理确保原子性，或接受这种 "eventually consistent" 的行为。

---

## 九、方案自身的可维护性

方案文档现在是 **1272 行、25 个章节**。结构是：
```
§1-7   改动清单（早期）
§8-20  问题补充（中期）
§21    二审修正
§22    三审修正
§23    新功能（权限体系）
§24    四审修正
§25    新功能（移除历史限制）
```

**问题**：修正以追加方式写入，早期章节的错误代码仍在，只在末尾修正。读者需要：
1. 先读 §4（错误版本）
2. 跳到 §16 看修正
3. 再跳到 §21.8 看进一步修正
4. 再跳到 §24.5 看标注建议

这种"日记流"结构在迭代中自然形成，但对实施者不友好。

**建议**：在最终定稿时，将修正合并回原始章节，删除修正附录。或至少在每个需要修正的章节开头加 `> **⚠️ 已修正**：详见 §XX`。

---

## 汇总

| # | 问题 | 类别 | 严重性 |
|---|------|------|--------|
| 1 | 方案范围从"清理"漂移到"重新设计" | 范围管理 | **HIGH** |
| 2 | §20 VFSMediaService 与已有 `vfs_image_dedup.py` 功能重叠 | 基础设施冲突 | **HIGH** |
| 3 | §25 移除 DB limit 后无加载上限，活跃用户数千条消息 | 性能 | **HIGH** |
| 4 | `func.json_extract()` 全表扫描替代 B-tree 索引查询 | 性能 | HIGH |
| 5 | ChatService 从 715 行对话引擎膨胀为 ~915 行"上帝类" | 架构退化 | MEDIUM |
| 6 | §11 清理逻辑与已有 `agent_cleanup_service.py` 关系未定义 | 代码组织 | MEDIUM |
| 7 | 执行顺序（6 步）已无法覆盖 25 个章节 | 文档完整性 | MEDIUM |
| 8 | `_save_conversation()` 不写 `session_id`，与 `_load_history()` 查询不一致 | 数据完整性 | MEDIUM |
| 9 | Session memory service 已知 bug 在重构中未被修复 | 遗漏机会 | MEDIUM |
| 10 | 去重从索引查询降级为 JSON 全表扫描 | 性能退化 | MEDIUM |
| 11 | 早期章节未合并修正，方案文档呈"日记流"结构 | 可读性 | LOW |
| 12 | `agent_tools_service.py` 是 6 行 shim，方案中未提及 | 发现性 | LOW |

---

## 全局修缮趋势

| 审计轮次 | 视角 | CRITICAL | HIGH | MEDIUM | LOW |
|----------|------|----------|------|--------|-----|
| 一审 | 细节 | 3 | 4 | 5 | 3 |
| 二审 | 细节 | 3 | 4 | 5 | 2 |
| 三审 | 细节 | 2 | 2 | 3 | 3 |
| 四审 | 细节 | 0 | 3 | 4 | 2 |
| 五审 | **全局** | 0 | **4** | **6** | **2** |

细节 CRITICAL 已清零，但从全局视角看，性能退化（JSON 全表扫描、无上限 DB 加载）和架构漂移（范围膨胀、上帝类、功能重叠）是新的结构性风险。

## 关键建议

1. **拆分文档** — Layer 1（清理，本次执行）+ Layer 2（新功能设计，后续）
2. **§20 改为扩展现有 `vfs_image_dedup.py`** 而非新建 VFSMediaService
3. **§25 保留合理的 DB limit（如 200 条）** — 不全量加载，压缩作为深层保护
4. **评估 JSON 查询性能** — 对 `ChatHistory.meta` 的去重查询加入性能预估
5. **标注 ChatService 职责边界** — 哪些属于它，哪些属于 ChannelService/独立服务
6. **利用重构窗口修复 session_memory_service 已知 bug**
