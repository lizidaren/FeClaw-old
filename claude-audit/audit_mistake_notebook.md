# FeClaw Agent 错题本 — 全链路审计报告

> 审计日期: 2026-05-30
> 审计范围: Skills 系统 → Agent 执行 → VFS 落盘 → 管理 → 分享 → 打印/导出的完整链路

---

## 一、当前实现

### 1.1 架构

```
用户说"整理错题"
  → Skills INDEX (系统提示词中) 匹配关键词
  → Agent 自行读取 /public/feclaw/skills/mistake-notebook.md
  → Agent 按 skill 文件指示：
       mkdir -p /workspace/mistakes/
       echo "{markdown内容}" > /workspace/mistakes/xxx.md
       cp {图片} /workspace/mistakes/
  → Agent 告知用户"已记录"
```

### 1.2 涉及文件

| 文件 | 角色 |
|------|------|
| `public/feclaw/skills/INDEX.md` | 技能索引，注入系统提示词 |
| `public/feclaw/skills/mistake-notebook.md` | 错题整理 Skill 定义 |
| `services/chat_service.py:282` | 反幻觉规则："保存到错题本"需有工具调用 |
| `services/chat_service.py:310-313` | Skills INDEX 注入逻辑 |
| `services/agent_init_service.py:35,103` | 默认 identity 提及"错题分析" |
| `services/tools/file_ops.py` | file_write / file_read（Agent 用来操作文件） |
| `services/tools/share_tools.py` | create_share_link（Agent 可手动分享单个文件） |
| `services/share_service.py` | HMAC 签名分享 token 服务 |
| `routers/share.py` | 分享链接解析路由 |

### 1.3 结论

**错题本在代码层的支持为零** — 它完全是一个 prompt 文件。Agent 把它当作指令读取，然后用通用文件工具手动操作 VFS。所有"错题本功能"的存在仅仅是因为 Agent 遵从了这个 prompt。

---

## 二、全链路逐环节审计

### 2.1 记录落盘 — P0

**现状**: Agent 手动调 `file_write` 或 `echo` 写入 `/workspace/mistakes/`

**问题**:
- 无格式校验：Agent 写的内容可能偏离模板（漏字段、格式错误）
- 无原子性：文件可能写一半
- 无去重：同一道题可能被重复记录
- Agent 可能"声称保存"但未执行工具调用（仅靠 prompt 警告 `chat_service.py:282`，无代码层验证）

**风险**: 用户以为错题存了，实际上没有。

### 2.2 结构化查询 — P0

**现状**: 要查错题，只能 `ls /workspace/mistakes/` 列出文件，再 `cat` 查看内容

**缺失**:
- 无"按科目筛选"（所有数学错题）
- 无"按错因筛选"（所有知识点盲区）
- 无"按日期/知识点/出处搜索"
- 无分页、排序

**实际后果**: 用户想看"我数学有哪些错题"，需要 Agent 逐个 `cat` 所有文件然后人工总结，消耗大量 token。

### 2.3 浏览管理 — P1

**现状**: 无 UI。用户只能通过对话与 Agent 交互查看错题。

**缺失**:
- 无错题列表页面
- 无错题详情页（格式化渲染）
- 无统计面板（科目分布、错因分布、时间趋势）
- 每次查看都启动一轮 Agent 对话，浪费 LLM token

**对比**: 一个简单的 Web 页面就能做到的事，现在每次都要消耗几千 tokens。

### 2.4 分享 — P1

**现状**: Agent 可以调 `create_share_link` 分享单个 `.md` 文件

**已有能力**:
- `share_service.py`: HMAC 签名 token，7天过期
- `routers/share.py`: 解析 token，渲染 `.md` 为 HTML（带 KaTeX 数学公式）
- `share_tools.py`: Agent 可调用 `create_share_link(path)` 创建分享链接

**缺失**:
- Agent 需要手动为每个文件创建分享链接（不会主动做）
- 无"整个错题本"分享（一个链接包含所有错题，带导航）
- 分享页无打印 CSS
- 分享页只渲染单个文件，无列表上下文

### 2.5 打印 — P2

**现状**: 完全无打印支持

**缺失**:
- 无 `@media print` CSS
- Markdown 渲染的分享页没有针对纸张排版优化
- 无"打印全部错题"功能

### 2.6 导出 — P2

**现状**: 无

**缺失**:
- 无 PDF 导出
- 无"合并所有错题为一个 Markdown 文件"下载
- 无可打印 HTML 导出

### 2.7 统计 — P2

**现状**: 无

**缺失**:
- 无"各科目错题数量"
- 无"常见错因分布"
- 无"薄弱知识点排行"
- 这些对学习非常有价值，但完全依赖 Agent 现场统计（不准确且浪费 token）

### 2.8 复习提醒 — P3

**现状**: 无

**可能方向**: 基于 cron_tools 定期提醒用户回顾错题，按艾宾浩斯曲线推送

---

## 三、扩展性风险

当前如果新增"英语单词本"（已有 `vocabulary-notebook.md` skill），同样面临上述所有缺口。如果继续为每个笔记本单独开发：

| 笔记本 | 需要开发 |
|--------|---------|
| 错题本 | DB表+API+UI+分享 |
| 单词本 | DB表+API+UI+分享 |
| 文言文词本 | DB表+API+UI+分享 |
| 易错字本 | DB表+API+UI+分享 |
| ... | O(n) 无限增长 |

**这不是可持续的路径。**

---

## 四、总结

| 环节 | 状态 | 说明 |
|------|------|------|
| Skill 定义 | ✅ 有 | prompt 文件存在且详细 |
| 记录落盘 | ⚠️ 弱 | 依赖 Agent 手动执行，无校验 |
| 结构化存储 | ❌ 无 | 纯 VFS 散文件，无 frontmatter/DB |
| 查询/筛选 | ❌ 无 | 只能 ls + cat |
| 管理 UI | ❌ 无 | 只能通过对话 |
| 统计 | ❌ 无 | |
| 分享 | ⚠️ 半 | 可分享单文件，需 Agent 手动调用 |
| 打印 | ❌ 无 | |
| 导出 | ❌ 无 | |
| 复习提醒 | ❌ 无 | |
| 扩展性 | ❌ 无 | 每新增一种笔记本需全套开发 |

**核心结论**: 错题本功能目前只有一个 Skill prompt 文件。Agent 能做，但**不可靠、不可管理、不可分享、不可扩展**。需要建立通用笔记本框架来系统性解决这些问题。
