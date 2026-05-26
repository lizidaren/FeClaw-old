# 综合实施计划

> 2026-05-26 制定
> 覆盖：VFS 自动向量化 / Skills 系统 / 错题本示例 Skill / bwrap Bash 修复

---

## 一、现状与目标

### 现有能力
| 模块 | 状态 | 说明 |
|:----|:----|:------|
| VFS 文件操作 | ✅ | `echo`, `cp`, `mv`, `mkdir`, `cat` 等 16+ 命令可用 |
| public/ 目录 | ✅ | 目录存在，但为空文件 |
| 系统提示词注入 | ✅ | `build_system_prompt()` 已支持从 `/public/feclaw/` 读文件注入 |
| VectorSearchService | ✅ | Qwen3 embedding + COS 向量桶，`search()` 已实现 |
| bwrap | ✅ | 已安装 0.4.0，SandboxManager 可用 |
| 默认技能提示（内联） | ✅ | tools/principles/image_processing 等有 inline fallback |

### 目标
1. **VFS 自动向量化** — 写 .md/.txt 时自动分块嵌入
2. **Skills 系统** — `/public/feclaw/skills/` 下放 .md 引导文件，赋能 Agent 特定能力
3. **错题本 Skill** — 首个示例 Skill，引导 Agent 整理错题、复制图片、写错题 MD
4. **bwrap Bash 修复** — 确保 `cp`, `python3` 等真实 bash 操作在沙箱内可用
5. **Skills 注入系统提示词** — 告诉 Agent「有 Skills 可用，按需查阅」

---

## 二、分步实施

---

### Phase 1：Skills 系统 + 错题本示例 + 重写系统提示词注入

#### 1.1 创建 Skills 目录结构

```
/public/feclaw/skills/
├── INDEX.md            ← 技能索引，描述每个 Skill 的用途和触发关键词
└── mistake-notebook.md ← 错题本 Skill
```

**`INDEX.md` 内容：**

```markdown
# FeClaw Skills

Skills 是按需加载的能力引导文件。当你遇到以下场景时，查阅对应的 Skill 文件：

## 可用 Skills

| Skill | 触发关键词 | 文件 | 说明 |
|:------|:-----------|:-----|:------|
| 错题整理 | 错题、错题本、整理错题、记录错题 | `skills/mistake-notebook.md` | 帮用户整理拍照/手写的错题 |

## 使用方式

当用户表达的需求与上表触发关键词匹配时：
1. 读取对应的 Skill 文件
2. 按文件中的步骤执行
3. 完成后告知用户
```

**`mistake-notebook.md` 内容：**

```markdown
# Skill: 错题整理

当用户需要整理/记录错题时，按以下步骤执行：

## 1. 建立错题目录
- 执行: `mkdir -p /workspace/mistakes`
- 如果用户指定了科目（如数学），创建子目录: `mkdir -p /workspace/mistakes/数学`

## 2. 记录错题
每道错题创建一个独立 Markdown 文件，格式：

```markdown
# 错题记录 — {日期}_{序号}

## 题目
{题目内容 / 图片引用}

## 我的错误解答
{用户当时写的错误答案}

## 正确答案与解析
{正确答案及解析过程}

## 错因分析
{知识点盲区 / 粗心 / 思路错误 / 概念混淆}

## 复习提示
{下次复习时需要注意的点}
```

### 2a. 用户发图片
如果用户以图片形式发送题目：
1. 将图片复制到错题目录: `cp {图片VFS路径} /workspace/mistakes/{科目}/`
2. 创建对应的 .md 文件，引用该图片

### 2b. 用户发文字
如果用户以文字形式发送题目和解答：
直接创建 .md 文件，填入文字内容

## 3. 整理后
- 告知用户已记录
- 可提供同类练习题巩固
```

#### 1.2 重写系统提示词注入策略

**当前模式**：`build_system_prompt()` 对每个 skill 都有 inline fallback
**新模式**：统一注入 Skills 索引，让 Agent 自行查阅

```python
# build_system_prompt() 中新增：

# Skills 系统（按需加载）
skills_index = self._read_vfs_file('/public/feclaw/skills/INDEX.md')
if skills_index:
    parts.append(f"【技能系统】\n{skills_index}")
```

同时保留现有的 tools/principles/image_processing 注入，但将内联 fallback 内容精简。

---

### Phase 2：VFS `cp` 命令图片复制增强

当前 `cp` 命令在 VFS 中已支持文件复制。需要确保：
1. VFS `cp` 正确处理图片文件（.jpg/.png/.gif）
2. 支持跨目录复制（如从微信接收目录复制到错题目录）

**改动**：`virtual_filesystem.py` 中的 `cp` 实现，检查是否为图片扩展名，复制时保留元数据。

---

### Phase 3：bwrap Bash 修复 + python3 沙箱执行

#### 3.1 现状问题

| 问题 | 说明 |
|:----|:------|
| python3 → SandboxManager | 特殊豁免，不走 VFS 命令管道，但有 bwrap 不可用时回退 subprocess 无隔离 |
| `cat file \| python3` | 管道到 `python3` 不支持（VFS 不认识 python3）|
| `python3 -c "..." > file` | 重定向被静默忽略 |
| `cp` 真实文件 | 目前 VFS 的 `cp` 是虚拟的 COS 操作，对于需要真实 bash 的场景（如 `python3 script.py`）不行 |

#### 3.2 修复方案

**目标**：确保 Agent 可以通过 bash 执行真实的文件操作（cp、python3 脚本等）

**方案**：Pipeline executor 末端检测 `python3`，转发到 SandboxManager

```python
# VFS execute() 中，当发现命令链中包含 python3 时：
if "python3" in command and not command.strip().startswith("python3"):
    # 管道场景: cat file | python3 -> 暂不支持，返回明确错误
    return "Error: 管道到 python3 暂不支持，请直接使用 python3 -c 执行"
```

同时，在 SandboxManager 中确保 `cp`、`mv` 等真实文件操作可正常执行。

---

### Phase 4：VFS 自动向量化

详见 `vfs_vectorization_plan.md`，此处只列关键步骤：

1. `services/vfs_markdown_chunker.py` — 按 Markdown 标题分块
2. `services/embedding_service.py` — Qwen3 embedding 封装
3. `services/vfs_indexer.py` — 异步调度器
4. `services/virtual_filesystem.py` — `echo()` 成功后加 Hook
5. `services/chat_service.py` — `build_system_prompt()` 中加向量搜索步骤

---

## 三、文件改动清单

### 新建文件

| 文件 | Phase | 说明 |
|:----|:-----|:------|
| `public/feclaw/skills/INDEX.md` | 1 | Skills 索引 |
| `public/feclaw/skills/mistake-notebook.md` | 1 | 错题本 Skill |
| `services/vfs_markdown_chunker.py` | 4 | Markdown 分块器 |
| `services/embedding_service.py` | 4 | Embedding API 封装 |
| `services/vfs_indexer.py` | 4 | 异步索引调度器 |

### 修改文件

| 文件 | Phase | 修改内容 |
|:----|:-----|:---------|
| `services/chat_service.py` | 1 | 新增 Skills INDEX.md 注入 |
| `services/chat_service.py` | 4 | 新增向量搜索注入 |
| `services/virtual_filesystem.py` | 2 | `cp` 图片支持增强 |
| `services/virtual_filesystem.py` | 3 | python3 管道错误提示 |
| `services/virtual_filesystem.py` | 4 | `echo()` Hook 触发索引 |
| `services/sandbox_manager.py` | 3 | bwrap bash 真实文件操作支持 |
| `services/vector_search_service.py` | 4 | 可复用或整合 |

---

## 四、实施顺序建议

```
Phase 1: Skills 系统 + 错题本
  ├── 创建 public/feclaw/skills/INDEX.md
  ├── 创建 public/feclaw/skills/mistake-notebook.md  
  └── chat_service.py 注入 INDEX.md
  ↓
Phase 2: cp 图片复制增强
  └── virtual_filesystem.py cp 增强
  ↓
Phase 3: bwrap Bash 修复
  ├── virtual_filesystem.py python3 处理
  └── sandbox_manager.py bash 操作修复
  ↓
Phase 4: VFS 自动向量化
  ├── 分块器 → embedding → 索引器
  ├── VFS Hook
  └── 对话 RAG 注入
```

---

## 五、预期效果

**用户拍一道错题给 Agent：**

```
用户: [发图片] "帮我记录这道错题"

Agent 分析:
  → 关键词匹配: "记录" + "错题" → 触发 mistake-notebook Skill
  → 读取 skills/mistake-notebook.md
  → Step 1: mkdir -p /workspace/mistakes/数学
  → Step 2a: cp 图片 /workspace/mistakes/数学/
  → 创建 /workspace/mistakes/数学/2026-05-26_001.md
  → 写入: 题目（引用图片）、解答、解析、错因、复习提示
  ↓ (自动触发 Phase 4 向量化)
  → 错题 MD 被分块 + 嵌入
  → 下次 Agent 搜索 "导数 错题" 时能召回
```

最终效果：VFS 本身就是错题本，向量化让知识可搜索，Skills 让 Agent 知道怎么做。**
