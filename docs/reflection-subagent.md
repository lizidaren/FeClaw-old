# Reflection SubAgent 设计

> 在 SessionMemory 提取之前，对一轮对话进行事实核查，标记错误和存疑信息，
> 防止错误信息被摘要提取后进入向量搜索，造成历史污染。
> 
> 同时：发现当前对话中的事实错误后，通过 SR 注入及时通知主模型纠正。

---

## 一、架构位置

```
用户输入 → Agent 回复
    ↓
┌──────────────────────────────────────────────────────┐
│ [并行] 两个后台 SubAgent                            │
│                                                      │
│  SessionMemory SubAgent          Reflection SubAgent │
│  （独立计数器：首触5+增量3）     （独立计数器：增量10）│
│       ↓                                ↓            │
│  session_memory.md               reflection.md      │
│  （摘要→建索引）                  （核查报告）       │
│                                                      │
│  SessionMemory 完成后：                              │
│  → 如果 reflection.md 有 ❌，追加标注后重写           │
│                                                      │
│  Reflection 完成后：                                 │
│  → 如果发现有 ❌ 错误，标记 reflection.md 为"未消费"  │
└──────────────────────────────────────────────────────┘
    ↓
用户下一条消息到达
    ↓
build_system_prompt()
  ├── soul.md
  ├── USER.md
  ├── 知识注入
  ├── 规则注入
  └── [新增] 检查 reflection.md
        ├── 有 ❌ 且 "未消费" → 注入【信息更正】段落
        ├── 标记为"已消费"
        └── 无 ❌ → 跳过
    ↓
LLM 回复（带更正上下文）
```

---

## 二、触发策略

### 独立计数器

Reflection 有自己的触发计数器，不与 SessionMemory 绑定：

```python
class ReflectionConfig:
    # 增量触发间隔
    MIN_MESSAGES_BETWEEN_REFLECTIONS = 10  # 新增 10 条消息后才再次触发
    
    # 特殊触发点
    TRIGGER_ON_END_CONVERSATION = True     # end_conversation 时也跑
    
    # 模型
    MODEL = "deepseek-v4-flash"
    ENABLE_THINKING = True                 # 测试证实更好
    SEARCH_MODE = "balanced"               # 公有搜索，防止污染
    
    # 超时
    TIMEOUT = 90                           # 最长 90 秒
```

### 触发点

| 触发点 | 说明 |
|:------|:-----|
| **消息增量达到 10** | 自上次 Reflection 以来新增 >= 10 条消息 |
| **end_conversation** | 用户结束对话时，对整段对话做一次全面核查 |

### 不触发的情况

- 最后一轮对话只有问候/告别/简单确认（"好的""谢谢""再见"）
- 对话全是工具调用结果（无用户/AI 的事实性陈述）
- 上一轮 Reflection 仍在运行中（防积压）

---

## 三、Reflection 的输出消费

这是核心设计点。Reflection 发现了错误，然后呢？

### 消费路径 1：通知当前对话（及时纠正）

**目标**：上轮说了错的，用户下条消息进来时，AI 已经知道要纠正了。

```
Reflection 完成，发现 ❌ 错误
    ↓
标记 reflection.md 为 ❌ "未消费"
    ↓
用户下一条消息到达
    ↓
build_system_prompt() 检查 reflection.md
    ↓
发现 ❌ 且 "未消费"
    ↓
注入【信息更正】段落到 system prompt：
  【⚠️ 上轮信息更正】
  您在上轮对话中说"罗湖图书馆有4层"，但经查证该信息有误。
  实际：罗湖图书馆新馆为 21 层建筑（地上）。
  请在本轮回复中适时纠正。
    ↓
标记 reflection.md → "已消费"
    ↓
LLM 带着更正上下文回复
```

**优点**：
- 同一对话内就能纠正，不需要等下一轮 SessionMemory 更新
- 自然融入 LLM 回复，不突兀（LLM 可以说"对了，我核实了一下，我之前说的有误…"）

**缺点**：
- 需要用户再发一条消息才能触发（如果用户直接走了不发了，那就走路径 2）
- 如果用户发的内容和更正完全无关，AI 突然说"对了之前XX说错了"可能显得奇怪

### 消费路径 2：下游 RAG 防污染（跨会话）

**目标**：其他会话命中这条摘要时，看到的是有标注的版本。

```
SessionMemory 下一轮增量更新时
    ↓
读取 reflection.md
    ↓
如果发现 ❌ 标记，在对应条目尾部追加：
  ## ⚠️ 待确认信息
  - [罗湖图书馆楼层] → 搜索证实为 21 层（❌ 错误）
    ↓
重写 session_memory.md（追加标注版）
重新向量索引
```

**优点**：
- 未来其他会话通过 RAG 命中时，LLM 会看到"⚠️ 存疑"标注
- 不需要依赖用户继续发消息

### 消费路径 3：end_conversation 全量审查

```
用户调用 end_conversation
    ↓
Reflection 对整段对话做全量核查
    ↓
更新 session_memory.md 标注
    ↓
最终版写入/建索引
```

---

## 四、完整工作流程示意

### 场景：同一对话内的纠正

```
轮次 1：用户问"罗湖图书馆有几层？" → AI 答"4层" ← ❌ 错误
轮次 1 结束：
  SessionMemory 触发？→ 新消息不够？→ 跳过
  Reflection 触发？→ 新消息不够（第1轮）？→ 跳过

轮次 2-4：用户继续问别的问题（3轮对话）
轮次 4 结束：新增消息 >= 10？→ 达到阈值
  并行走：
  SessionMemory → 提取摘要 → 写入（无标注）
  Reflection → 核查 → 发现 ❌ "4层为错误，实际21层"
    → 写入 reflection.md，标记 "未消费"

轮次 5：用户发新消息
  build_system_prompt → 检查 reflection.md → 有 ❌ 未消费
    → 注入【信息更正】段落
  LLM 回复 → 自然纠正："对了，我核实了一下…"
  reflection.md → "已消费"

此后 SessionMemory 增量更新时：
  → 读取 reflection.md → 有 ❌ 记录
  → 之前写的摘要追加标注 → 重写 → 重新建索引
```

### 场景：用户直接结束对话

```
用户调用 end_conversation
  ↓
Reflection 对整段对话做全量核查
  ↓ (并行)
SessionMemory 做最终摘要
  ↓
Reflection 完成后 → 读取 → 追加标注
  ↓
最终版 session_memory.md（含标注）→ 建索引
```

---

## 五、文件设计

### reflection.md 格式

```markdown
# 事实核查报告

## 状态
consumed: false          # false = 未消费，true = 已由 SR 注入
generated_at: 2026-05-31 13:30

## 发现的问题
1. ❌ [严重] 罗湖图书馆"建筑一共4层"
   - 原文：AI 回答"建筑一共有4层"
   - 事实：新馆 21 层（地上，已开放 1~10 层），旧馆 5~6 层
   - 证据：多源搜索一致证实
   - 置信度：高

2. ⚠️ [存疑] 一层功能描述
   - 原文："一层是总服务台和报刊阅览区"
   - 搜索发现：新馆 1F 总服务台 ✅，但报刊阅览区不在 1F
   - 置信度：中
```

### 存储位置

```
VFS /workspace/agent/reflection.md  （覆写模式，仅保留最近一轮）
```

### 消费标记

`consumed: false/true` 是一个简单的状态标记，供 `build_system_prompt()` 检查用。

---

## 六、利弊分析

### 优点

| # | 优点 | 说明 |
|:-:|:----|:-----|
| ① | **错误可追溯纠正** | 通过 SR 注入，同一对话内就能纠正错误 |
| ② | **跨会话防污染** | SessionMemory 标注后，RAG 命中时不会误导 |
| ③ | **异步无阻塞** | fire-and-forget 不影响用户交互 |
| ④ | **end_conversation 兜底** | 用户结束对话时做全量审查，双层保险 |
| ⑤ | **公有搜索隔离** | 不用私有知识库搜，不会循环污染 |
| ⑥ | **深度思考效果好** | 测试证实精准识别错误 |

### 缺点

| # | 缺点 | 说明 |
|:-:|:-----|:------|
| ① | **额外 LLM 成本** | 每 10 轮消息 + 每次结束对话多一次深度思考 + 搜索调用 |
| ② | **纠正滞后 1 轮** | SR 注入需要等用户下条消息才能生效，不能立即撤回 AI 的上一条回复 |
| ③ | **无关话题可能串** | 用户问 A 话题，但 Reflection 在纠正上轮 B 话题的错误，AI 的纠正可能打断 B→A 的流畅性 |
| ④ | **搜索成本** | Qwen 搜索每次 ~30-60 tokens 但需要 ~4s 网络延迟 |
| ⑤ | **搜索质量** | Reflection 依赖搜索结果，搜索出错则结论可能跟着错 |

### 滞后性问题

滞后性不再是核心问题，因为：
- **方案 B** 异步执行，SessionMemory 先写无标注版，Reflection 完成后触发重写
- **SR 注入** 在同一对话的下一条消息中纠正
- **end_conversation** 兜底最终版本

用户交互 0 延迟，只有标注有时间差。

---

## 七、Global Reflection（远期规划）

> 通过 Agent 级 Heartbeat 定时器对 VFS 中所有 MD 文件进行全盘事实核查。

### 和 Conversation Reflection 的分工

| 维度 | Conversation Reflection | Global Reflection |
|:----|:----------------------|:-----------------|
| **范围** | 最新一轮对话 | 所有 MD 文件（soul/identity/USER/memory/session_memory…） |
| **时机** | 消息增量 >= 10，或 end_conversation | Heartbeat 定时器 + 增量检测 |
| **输出** | reflection.md + SR 注入纠正 | 错误更正 + 可选推送 |
| **目标** | 防止当面说错 | 防止历史档案污染未来 |

### Global 能抓住 Conv 漏掉的错误

- 上周 session_memory.md 记错了一个结论 → Conv 扫不到 ✅ Global 扫到
- memory.md 写了一条不对的"用户偏好" → Conv 不审查 ✅ Global 扫到
- soul.md 过时的知识定义 → Conv 不审查 ✅ Global 扫到
- USER.md 推理出错误的画像结论 → Conv 不审查 ✅ Global 扫到

### 推送策略（WeChat 通道）

WeChat 允许在用户发消息后 24h 内主动回复，不超过 10 条则不会被拒绝。

```
Global Reflection 找到错误
  ↓
检查置信度 + 风险等级
  │
  ├── 🔴 高置信度 + 高风险
  │     → 主动推送到 WeChat
  │     "抱歉，我之前关于【某某】的回答有误，正确信息是……"
  │
  ├── 🟡 高置信度 + 低风险（用户可能已不关心该话题）
  │     → 标注文件但不推送
  │     → 等用户下次聊天时 SR 注入纠正
  │
  └── ⚪ 中/低置信度
        → 仅文件标注，不做主动操作
```

**原则：主动推送只给铁证如山的错误。**

### 落地节奏

| 阶段 | 内容 | 条件 |
|:---:|:----|:-----|
| Phase 1 | Conversation Reflection 上线运行 | 当前任务 |
| Phase 2 | Global 文件扫描（仅标注，不推送） | Conv Reflection 稳定运行 1 周后 |
| Phase 3 | 开放推送（限 🔴 高置信度+高风险） | Phase 2 验证质量达标后 |
