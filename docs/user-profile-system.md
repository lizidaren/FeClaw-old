# User Profile 系统设计

> 基于 ECNUClaw 的 5 维学习者画像理论框架，结合教育心理学理论基础（布鲁姆分类、ZPD、自我效能、归因理论、ICAP、Kort 学习螺旋等），为 FeClaw Agent 构建 Agent 级用户认知档案。
> 
> 设计理念：每个 Agent 对每个用户维护独立的动态印象，就像每个好朋友对你都有不同的了解。

---

## 一、核心概念

### 1.1 Agent 级画像

```
User「李小明」
    ├── Agent「数学学伴」→ profiles/小明.profile.md（画像A）
    ├── Agent「作文助手」→ profiles/小明.profile.md（画像B）
    └── Agent「英语陪练」→ profiles/小明.profile.md（画像C）
```

每个 Agent 维护独立的 `profiles/{user_id}.md` 文件。不同 Agent 对同一用户的观察互不干扰。

### 1.2 user.md 进化

**之前**：`user.md` 是用户注册时的静态自述，创建后几乎不再修改。

**之后**：`user.md` = 静态自述 + **动态观察合并**。同一文件，两部分内容：

```
# 李小明

## 个人信息       ← 用户自述（初始）+ SubAgent 补充（持续更新）
- 年级：高一
- 学校：深圳中学
- 选科：物化生（2026-05-31 补充）
- 兴趣：编程、AI（2026-05-31 补充）

## Agent 观察    ← UserProfile SubAgent 维护（持续积累）
- 沟通风格：追问型、喜欢具体例子
- 学习态度：认真但容易在难题前受挫

## 学习画像      ← UserProfile SubAgent 维护（仅学习对话更新）
> 最近更新：2026-05-31

### 认知
- 布鲁姆水平：理解（趋势↑ 从记忆到理解）
- ZPD：独立完成分数乘法，帮助下完成分数除法
- SOLO：多点结构（能列出步骤但未关联）
- 知识追踪：
  - 分数乘除法：掌握度 0.7（置信度：中）
  - 通分：掌握度 0.3（置信度：中）

### 情感与动机
- 自我效能：0.55（趋势↓ 最近3轮有下降）
- Kort 螺旋位置：困惑→挫折边界（需干预）
- 归因风格：健康（可控归因）/ 不健康（不可控归因）/ 混合
- 成就目标：掌握-趋近 / 表现-回避（可判断时标注）

### 学习行为
- ICAP 参与模式：主动（Active）→建构（Constructive）
- 思维模式：成长型 / 固定型（附依据）
- 元认知水平：中（能监控但不评估）
- 策略偏好：引导式 / 探索式 / 协作式

### 自适应建议
- 当前需要鼓励还是挑战
- 讲解的抽象程度调整
- 下一阶段关注点
```

### 1.3 自述 vs 观察的分工

| 维度 | 个人信息（自述） | Agent 观察 + 学习画像（推断） |
|:----|:----|:----|
| 来源 | 用户注册 + 主动告知 | SubAgent 从对话中推断 |
| 性质 | 用户想让 Agent 知道的 | Agent 自己观察到的 |
| 准确性 | 用户确认 | LLM 推断，标注置信度 |
| 更新触发 | 用户主动告知 | SubAgent 按阈值触发 |
| 可覆盖 | 用户可随时修改 | 长期积累，不轻易删除 |

---

## 二、触发策略（混合方案）

### 2.1 触发条件

```python
class UserProfileConfig:
    # 首触
    MIN_MESSAGES_TO_INIT = 5          # 同 SessionMemory
    
    # 增量（比 SessionMemory 稀疏）
    MIN_MESSAGES_BETWEEN_UPDATES = 8  # SessionMemory 是 3
    
    # 特殊激活（立即触发）
    STRONG_SIGNAL_KEYWORDS = {
        "learning": ["听不懂", "明白了", "终于懂了", "还是不会", "做对了"],
        "interest": ["我最喜欢", "我对…感兴趣", "我想学"],
        "info": ["我是", "我选了", "我今年"],
    }
    
    # 冷却期（防止频繁更新）
    MIN_SECONDS_BETWEEN_UPDATES = 300  # 5 分钟
```

### 2.2 阈值判断流程

```
对话完成
    │
    ├── 检测特殊信号 → 有 → 立即激活
    │
    └── 无特殊信号
         ├── 未初始化 → 消息数 >= 5 → 激活
         └── 已初始化 → 新消息 >= 8 → 激活
                        否则 → 跳过
```

### 2.3 对话类型过滤（SubAgent 内部判断）

SubAgent 收到对话后，先做一步类型判断：

| 对话类型 | 处理方式 |
|:---------|:---------|
| **学习型** | 全量提取：认知 + 情感 + 学习行为 + 自适应建议 |
| **闲聊型** | 仅更新 Agent 观察（兴趣、性格），跳过学习画像。**如果没有有价值的观察信号，就不写任何东西。不要为分析而分析。** |
| **简单查询** | 例如"帮我查一下复数高考题" → 简单记录兴趣方向，不做深度学习画像分析 |
| **混合型** | 消息级拆分：学习部分更新画像，非学习部分只记观察 |

---

## 三、Service 接口

### 3.1 `services/user_profile_service.py`

```python
class UserProfileService:
    """Agent 级用户画像服务"""
    
    ### 读写
    def get(self, agent_hash: str, user_id: str) -> str | None
        """读取当前 user.md 内容"""
    def save(self, agent_hash: str, user_id: str, content: str)
        """写入更新后的 user.md"""
    
    ### 触发判断
    def should_extract(self, messages, profile_path, last_extract) -> dict
        """判断是否应触发画像提取"""
    
    ### 提取执行
    async def extract(self, agent_hash: str, messages: list[dict]) -> bool
        """异步执行子 Agent 提取"""
    
    ### SR 注入
    def build_injection(self, profile_text: str) -> str
        """从 user.md 生成注入文本"""
    def has_learning_profile(self, profile_text: str) -> bool
        """检查是否有学习画像内容"""
```

### 3.2 `services/user_profile_tools.py`

```python
# 受限工具（仅 SubAgent 可用）
tools = [
    user_profile_read,   # 读取当前 user.md
    user_profile_write,  # 写入更新后的 user.md（覆写模式）
]
```

Schema 设计与 SessionMemory 对仗：

```python
USER_PROFILE_READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": "user_profile_read",
        "description": "读取当前 Agent 对用户的认知档案。在更新前先读取现有内容。",
        ...
    }
}

USER_PROFILE_WRITE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "user_profile_write", 
        "description": "写入更新后的用户画像到 user.md。与现有内容合并后覆写。",
        ...
    }
}
```

---

## 四、SubAgent 提示词设计

### 4.1 提取提示词

```
你是当前 Agent 的「用户观察助手」。你的任务是从对话中捕捉关于这位学生的信号，
更新 Agent 对该用户的认知档案（存于 /workspace/agent/USER.md）。

## 工作流程
1. 先用 user_profile_read 读取现有的 user.md
2. 分析对话类型
3. 提取信号
4. 用 user_profile_write 写入更新后的完整 user.md

## 对话类型判断
- **学习型**：涉及知识学习、解题、概念理解等 → 全量分析
- **闲聊型**：问候、日常聊天、非学习内容 → 只记兴趣/性格/沟通风格
  → 如果没有有价值的观察，不要写任何东西，直接返回
- **简单查询**：用户问"帮我查一下XX资料"等 → 仅记录兴趣方向，不做深入分析
  → 例如"用户好像对XXXX感兴趣"
- **混合型**：消息级拆分处理

## 信号提取框架

### 适用于所有类型的信号
- 个人信息（用户主动补充的年级、选科、兴趣等）
- 沟通风格（追问型/接受型/反抗型）
- 兴趣领域
- 性格观察

### 仅适用于学习型对话的信号
- 布鲁姆认知层次 +趋势
- ZPD 感知
- SOLO层次
- 知识追踪（知识点+掌握度+置信度）
- 自我效能感 +趋势
- Kort 学习螺旋位置
- 归因风格倾向
- 成就目标导向
- ICAP 参与模式
- 思维模式
- 元认知水平
- 自适应策略建议

## 输出规则
1. 每个结论注明依据（引用学生原话）
2. 标注置信度（高/中/低）
3. 趋势比绝对值重要（↑/→/↓）
4. 不确定就写"无法确定"
5. 旧信息标注「(可能已过时)」而非直接删除
6. 🔴 核心原则：不要为了分析而分析。
   如果是闲聊或简单查询，没有有价值的观察，
   就不更新 user.md，直接返回。
```

### 4.2 注入提示词（SR 侧）

SR 在构建 system prompt 时，若检测到 user.md 中有学习画像内容，注入以下文本到系统消息末尾：

```
【用户档案摘要】
- 年级：高一 | 选科：物化生
- 布鲁姆水平：理解（趋势↑）
- 薄弱：分数乘除法、通分
- 自我效能：中等（趋势↓）
- 策略偏好：引导式

【自适应教学建议】
1. 当前需要适当鼓励（最近有受挫经历）
2. 保持具体、可操作的引导水平
3. 重点巩固：分数运算
```

如果 user.md 中仅有人信息/Agent 观察（无学习画像），则不注入学习相关摘要（不影响正常对话）。

---

## 五、集成点

### 5.1 `feclaw_chat_service.py`

在消息/工具调用流程的后处理阶段，新增 UserProfile 触发检查：

```python
# 现有：SessionMemory 提取
if session_memory_service.should_extract(...)["should_extract"]:
    asyncio.create_task(session_memory_service.extract(messages))

# 新增：UserProfile 提取
if user_profile_service.should_extract(...):
    asyncio.create_task(user_profile_service.extract(agent_hash, messages))
```

两套触发逻辑独立运行，互不干扰。

### 5.2 `agent_executor.py`

在 `_build_system_prompt()` 方法中，在 soul.md / USER.md 加载之后，知识注入之前，增加画像注入：

```python
# 现有
soul = self._read_vfs_file("/workspace/agent/soul.md")
user_info = self._read_vfs_file("/workspace/agent/USER.md")

# 新增：检查并注入画像摘要
if user_profile_service.has_learning_profile(user_info):
    injection = user_profile_service.build_injection(user_info)
    system_parts.append(injection)
```

### 5.3 `session_memory_tools.py` 不对仗

UserProfile 使用独立的路径和工具集，不与 SessionMemory 共享：

| | SessionMemory | UserProfile |
|:--|:--|:--|
| 文件路径 | `session_memory.md` | `USER.md` |
| 工具 1 | `session_memory_read` | `user_profile_read` |
| 工具 2 | `session_memory_write` | `user_profile_write` |
| 触发间隔 | 3 条消息 | 8 条消息 |
| VFS 位置 | agent 工作区 | agent 工作区 |

---

## 六、实现清单

### Phase 1：Service + Tools（当前任务）

- [ ] `services/user_profile_service.py` — 核心服务
  - [ ] `UserProfileConfig` — 阈值配置
  - [ ] `UserProfileService` — 读写/触发/提取
  - [ ] `EXTRACTION_SYSTEM_PROMPT` — SubAgent 提示词
- [ ] `services/user_profile_tools.py` — 受限工具
  - [ ] `user_profile_read` schema + execute
  - [ ] `user_profile_write` schema + execute
- [ ] `feclaw_chat_service.py` — 集成触发

### Phase 2：SR 注入

- [ ] `agent_executor.py` — `_build_injection()` 方法 + `_build_system_prompt()` 中调用

### Phase 3：测试与调优

- [ ] 端到端对话测试
- [ ] 阈值调优
- [ ] 提示词迭代
