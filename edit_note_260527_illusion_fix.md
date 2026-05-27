# FeClaw 图片路径幻觉问题修复报告

- **日期**：2026-05-27
- **问题**：主模型 tool call 中幻觉图片 VFS 路径，例如实际路径 `/workspace/images/wechat_xxx.png` 被替换为 `/workspace/current_image.png`

---

## 1. 诊断

### 1.1 核心发现

搜索整个代码库，字符串 `current_image` **零匹配** —— 这是模型的纯粹幻觉。模型在无法找到真实路径时，倾向于编造自然语言占位符。

### 1.2 幻觉链路

```
图片上传 → 唯一时间戳命名 → 路径注入用户消息
    → 系统提示用占位符（"图片的VFS路径"）不指示来源
    → 上下文压缩丢失路径
    → 模型遗忘，编造 current_image.png
    → Agent Executor 无校验，照单全收
```

### 1.3 根因排序

| 优先级 | 问题 | 位置 |
|--------|------|------|
| P0 | `image_processing.md` 用通用占位符 `image_path="图片的VFS路径"` | `app/public/prompts/image_processing.md` |
| P0 | Agent Executor 对路径零校验 | `services/agent_executor.py:336-390` |
| P1 | L3/L4 上下文压缩丢失图片路径 | `services/message_compactor.py` |
| P1 | 每轮唯一文件名模型记不住 | `feclaw_chat_service.py`, `routers/wechat.py` |
| P2 | `file_read` 错误信息无帮助 | `services/tools/file_ops.py` |
| P2 | SmartRouter prefetch 可能也编造路径 | `services/smart_router.py` |

---

## 2. 修复措施

### 2.1 `image_processing.md` — 提示词修复（P0）

- 顶部新增路径规则警告
- `image_path="图片的VFS路径"` → `image_path="用户消息中「图片路径:」后面标注的路径，原样复制"`
- 明确禁止构造路径（列举 `current_image.png` 作为反例）

### 2.2 Agent Executor — 路径校验兜底（P0）

新增两个方法：
- `_extract_known_image_paths(messages)`: 从消息历史中提取所有 `图片路径:` / `已保存到` 标记的路径
- `_validate_path_with_hint(tool_name, args, messages)`: 工具调用失败时，检查路径参数是否在已知路径列表中，若不在则注入正确路径提示

触发条件：`file_read`/`file_write`/`spawn_subagent` 等工具的 `path`/`image_path` 参数返回 `Error:` 时

### 2.3 消息注入 — 增强路径可见性（P1）

所有图片路径注入点（6 处）增加警告：
```
⚠️ 后续任何工具调用中如需引用此图片，必须使用上述路径的值，
不得使用其他路径或自己构造路径（如 current_image.png 等）。
```
涉及文件：`feclaw_chat_service.py` + `routers/wechat.py`（4 处）

### 2.4 上下文压缩 — 保留路径元数据（P1）

- `_extract_user_intent()`: 检测 `图片路径:` 标记，截断后追加回摘要
- `_crash_group_to_summary()`: 摘要中新增 `图片: {paths}` 字段
- 新增静态方法 `_extract_image_paths()` 统一路径提取

### 2.5 `file_ops.py` — 错误信息增强（P2）

`file_read` 返回 `Error:` 时追加提示：
```
💡 提示：如果这是图片文件，请检查用户消息中「图片路径:」后面标注的路径。
不要自己构造或猜测路径（如 current_image.png），使用用户消息中标注的路径重新读取。
```

### 2.6 SmartRouter — 路径感知（P2）

SR_PROMPT 中 `prefetch` 字段说明增加：
```
⚠️ file_read/file_list 的路径必须从用户消息中提取，
禁止自己构造或猜测路径（如 current_image.png 等）。
如果用户消息中没有明确路径标注，不要预取文件读取。
```

---

## 3. 防护层次

| 层次 | 机制 | 场景 |
|------|------|------|
| **1. 提示词预防** | 系统提示 + 消息注入 + SR 提示明确要求使用真实路径 | 模型生成 tool call 前 |
| **2. 执行时校验** | Agent Executor 在工具失败时注入正确的路径提示 | 模型用了错误路径 |
| **3. 压缩时保留** | 上下文压缩不再丢弃图片路径 | 长对话路径信息不丢失 |
| **4. 错误时自纠** | file_read 失败时告知应使用的路径来源 | 模型收到错误后自纠正 |

---

## 4. 变更文件清单

| 文件 | 变更类型 |
|------|----------|
| `app/public/prompts/image_processing.md` | 提示词重写 |
| `services/agent_executor.py` | 新增 2 个方法 + 工具结果增强 |
| `services/feclaw_chat_service.py` | 消息格式增强 |
| `routers/wechat.py` | 4 处消息格式增强 |
| `services/message_compactor.py` | 3 处压缩逻辑修改 |
| `services/smart_router.py` | SR_PROMPT 增强 |
| `services/tools/file_ops.py` | 错误信息增强 |
