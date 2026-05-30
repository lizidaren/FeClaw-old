# FeClaw Agent 错题本 — 改进方案

> 日期: 2026-05-30
> 方案: 读侧 Collection 视图 + Agent 工具写入口（通用笔记本框架）

---

## 一、设计目标

**不建"错题本系统"，建一个"通用笔记本引擎"。**

新增任何类型的笔记本（单词本、文言文词本、易错字本...）只需写一个 YAML 配置文件 + 调整 Skill prompt，**零代码改动**。

---

## 二、架构

### 2.1 核心原则

```
VFS 是纯文件存储，完全不知道 Collection 的存在。
Collection 层是纯读侧"视图"，从 VFS 目录中扫描解析出结构化数据。
Agent 工具是唯一的写入口，保证文件格式一致。
```

### 2.2 架构图

```
┌──────────────┐      ┌─────────────────────┐      ┌──────────────┐
│   Agent      │─────▶│  collection_add     │─────▶│   VFS        │
│  (skill.md)  │      │  tool               │      │ (dumb store) │
└──────────────┘      │  - 读 collection.yaml│      │              │
                      │  - 校验 metadata     │      │ 仅存 .md     │
                      │  - 拼 frontmatter    │      │ 不知 Collection│
                      │  - 调 file_write     │      └──────┬───────┘
                      └─────────────────────┘             │
                                                          │
                                          读取目录         │
                                                          │
                      ┌─────────────────────┐             │
                      │ CollectionService   │◀────────────┘
                      │ - 扫描 VFS 目录      │
                      │ - 解析 YAML frontmatter            │
                      │ - 内存 LRU 缓存     │
                      │ - 聚合统计          │
                      │ - VFS 无感          │
                      └──────────┬──────────┘
                                 │
                      ┌──────────▼──────────┐
                      │ Collection API      │
                      │ Collection UI       │
                      │ Share / Export      │
                      └─────────────────────┘
```

### 2.3 为什么不需要新建 DB 表？

- 学生级笔记本通常 100-500 条记录
- 目录扫描 + frontmatter 解析 + 内存缓存完全够用
- `.md` 文件就是 source of truth，不引入第二份数据
- 如果未来性能不够，加一张轻量 `collection_cache` 表做可选加速，不影响架构

---

## 三、具体设计

### 3.1 Collection 定义文件

每个 Skill 目录下新增 `collection.yaml`，系统启动时扫描 `/public/feclaw/skills/*/` 自动注册：

```yaml
# /public/feclaw/skills/mistake-notebook/collection.yaml
collection_id: mistake-notebook
name: 错题本
directory: /workspace/mistakes/
item_label: 错题

filters:
  - key: subject
    label: 科目
    type: text
  - key: error_type
    label: 错因
    type: select
    options: [知识点盲区, 粗心, 思路错误, 概念混淆, 审题不清]
  - key: knowledge_points
    label: 知识点
    type: tags

list_fields: [subject, error_type, updated_at]
```

```yaml
# /public/feclaw/skills/vocabulary-notebook/collection.yaml (未来，零代码新增)
collection_id: vocabulary-notebook
name: 单词本
directory: /workspace/vocabulary/
item_label: 单词

filters:
  - key: language
    label: 语言
    type: select
    options: [英语, 日语, 韩语]
  - key: level
    label: 掌握程度
    type: select
    options: [生词, 模糊, 已掌握]
  - key: tags
    label: 标签
    type: tags

list_fields: [word, language, level, updated_at]
```

### 3.2 collection_add Agent 工具

替代 Agent 手动 `echo`，保证格式一致、元数据可查询：

```python
@tool(description="向笔记本添加一条记录。自动生成符合规范的 Markdown 文件并写入 VFS。", category="notebook")
def collection_add(
    self,
    collection_id: str,    # "mistake-notebook"
    title: str,            # "一元二次方程求根公式错误"
    content: str,          # Markdown 正文（题目、解答、解析...）
    metadata: dict,        # {"subject": "数学", "error_type": "知识点盲区", "knowledge_points": ["一元二次方程"]}
) -> str:
```

工具逻辑：
1. 读取 `collection.yaml`，校验 metadata 字段
2. 生成文件名：`{directory}/{title}_{YYYYMMDD}.md`
3. 拼接 YAML frontmatter + markdown body
4. 调用已有 `file_write` 写入 VFS
5. 返回文件路径

### 3.3 CollectionService（读侧）

```python
class CollectionService:
    """纯读侧 —— 扫描 VFS 目录，解析 frontmatter，缓存。"""

    def __init__(self, agent_hash: str):
        self._vfs = VFS(agent_hash)
        self._cache: dict = {}  # collection_id -> [(item, cached_at)]

    def _load_collection_defs(self) -> dict:
        """扫描 /public/feclaw/skills/*/collection.yaml，返回注册表"""
        ...

    def list_items(self, collection_id, filters=None, sort_by=None, page=1, page_size=20) -> dict:
        """列出条目，支持筛选、排序、分页"""
        items = self._scan(collection_id)  # 读 VFS 目录 + 解析 frontmatter
        # 应用 filters, sort, pagination
        return {"items": [...], "total": N, "page": page}

    def get_item(self, collection_id, item_id) -> dict:
        """单条详情: frontmatter + rendered HTML body"""
        ...

    def get_stats(self, collection_id) -> dict:
        """聚合统计: 按 filter 字段 group by count"""
        ...

    def _scan(self, collection_id) -> list:
        """扫描 VFS 目录，解析每个 .md 的 YAML frontmatter + 标题"""
        ...

    def _parse_frontmatter(self, content: str) -> tuple[dict, str]:
        """解析 ---\nkey: val\n---\n\nbody"""
        ...
```

### 3.4 通用 API

```
GET  /api/collections                          # 列出所有可用笔记本
GET  /api/collections/{id}/items               # 条目列表 ?subject=数学 &sort=-updated_at &page=1
GET  /api/collections/{id}/items/{item_id}     # 单条详情 (frontmatter + 渲染后的 HTML)
GET  /api/collections/{id}/stats               # 统计 (各科目数量、错因分布等)
```

路由由 `collection.yaml` 驱动，不写死任何业务字段。

### 3.5 通用 UI — 笔记本浏览页

`/console/collections` → 所有笔记本卡片

`/console/collections/{id}` → 笔记本浏览页：
- 左侧：筛选栏（由 `collection.yaml` 的 `filters` 驱动）
- 右侧：条目列表 + 排序 + 分页
- 点击：进入详情（Markdown 渲染 + KaTeX）

UI 组件完全由 `collection.yaml` 定义：
- `filters` → 渲染筛选控件
- `list_fields` → 渲染列表列
- `item_label` → 空状态文案

### 3.6 分享

复用现有 `share_service.py`，扩展 `collection` 模式：

```
POST /api/collections/{id}/share            → 创建笔记本分享 token
GET  /share/collections/{token}             → 只读笔记本页（列表+详情），无需登录
GET  /share/collections/{token}/items/{id}  → 单条详情
```

分享页包含 `@media print` CSS + KaTeX，可直接浏览器打印。

### 3.7 导出

```
POST /api/collections/{id}/export?format=pdf   → 合并 → PDF
POST /api/collections/{id}/export?format=md    → 合并 → 单个 .md 下载
POST /api/collections/{id}/export?format=html  → 可打印 HTML
```

PDF 生成可用 `markdown` + `weasyprint` 或 `pandoc`。

### 3.8 Skills 自动发现

`services/chat_service.py` 中的 Skills INDEX 加载逻辑改为：

```python
# 启动时扫描 /public/feclaw/skills/*/collection.yaml + skill.md
# 自动生成 INDEX 内容（而非手动维护 INDEX.md）
collections = scan_skills("/public/feclaw/skills/")
skills_index_text = generate_index(collections)  # 缓存，避免每次请求扫描
```

### 3.9 兼容性

已在 `/workspace/mistakes/` 下的旧文件（无 frontmatter）：
- `parse_frontmatter` 返回空 metadata
- 列表中仍能显示（标题从 `# xxx` 提取）
- 筛选字段为空，不影响浏览
- **无需迁移**

---

## 四、实施计划

### Phase 1: 框架基础

| # | 任务 | 文件 | 操作 |
|---|------|------|------|
| 1 | Collection 注册 + 解析引擎 | `services/collection_service.py` | 新建 |
| 2 | Agent 工具 | `services/tools/collection_tools.py` | 新建 |
| 3 | 通用 CRUD API | `routers/collections.py` | 新建 |
| 4 | 错题本 schema | `public/feclaw/skills/mistake-notebook/collection.yaml` | 新建 |
| 5 | Skill 目录重组 | `public/feclaw/skills/mistake-notebook/skill.md` | 移动+改内容 |
| 6 | Skills 自动发现 | `services/chat_service.py` | 修改 |
| 7 | 工具注册 | `services/tools/__init__.py` | 修改 |

### Phase 2: UI 和分享

| # | 任务 | 文件 | 操作 |
|---|------|------|------|
| 8 | 通用笔记本 UI | `templates/collections.html` | 新建 |
| 9 | 路由注册 | `main.py` | 修改 |
| 10 | 打印 CSS | `static/css/print.css` | 新建 |
| 11 | Collection 级分享 | `routers/share.py` | 修改 |
| 12 | 导出 API | `routers/collections.py` | 追加 |

### Phase 3: 验证

| # | 任务 | 说明 |
|---|------|------|
| 13 | 错题本接入验证 | Agent 对话创建 → API 可查 → UI 可看 → 可分享 → 可打印 |
| 14 | 单词本零代码接入 | 只加 `collection.yaml` → 自动出现完整功能 |
| 15 | 旧数据兼容验证 | 无 frontmatter 的旧错题仍可浏览 |

---

## 五、涉及文件总览

### 新建文件（6个）

| 文件 | 说明 |
|------|------|
| `services/collection_service.py` | 读侧扫描 + frontmatter 解析 + 缓存 + 统计 |
| `services/tools/collection_tools.py` | `collection_add` + `collection_list` + `collection_stats` 工具 |
| `routers/collections.py` | 通用笔记本 API |
| `templates/collections.html` | 通用笔记本浏览 UI |
| `static/css/print.css` | 打印样式 |
| `public/feclaw/skills/mistake-notebook/collection.yaml` | 错题本 schema |

### 修改文件（5个）

| 文件 | 改动 |
|------|------|
| `public/feclaw/skills/mistake-notebook/skill.md` | 从手动 echo 改为教 Agent 调 collection_add |
| `public/feclaw/skills/INDEX.md` | 可选：改为自动生成 |
| `services/chat_service.py` | Skills 发现逻辑 |
| `services/tools/__init__.py` | 注册 CollectionToolsMixin |
| `main.py` | 注册 collections 路由 |
| `routers/share.py` | 新增 collection 分享模式 |

### 不改动文件

| 文件 | 原因 |
|------|------|
| `models/database.py` | 不新建表 |
| `services/vfs/` | VFS 零改动 |
| `services/share_service.py` | 复用现有 HMAC token 机制 |
| `services/tools/file_ops.py` | collection_add 内部调用 file_write |
| `services/tools/share_tools.py` | 复用现有 create_share_link |

---

## 六、验证方式

1. **Agent 记录错题**: 对话"帮我记录这道数学错题" → Agent 调 `collection_add` → VFS 生成带 frontmatter 的 `.md` → 返回成功
2. **API 查询**: `GET /api/collections/mistake-notebook/items?subject=数学` → 返回正确列表
3. **UI 浏览**: 访问 `/console/collections/mistake-notebook` → 按科目筛选 → 点入详情
4. **统计**: `GET /api/collections/mistake-notebook/stats` → 返回各科目/错因分布
5. **分享**: 创建分享链接 → 匿名访问 → 浏览列表+详情 → 浏览器打印
6. **导出**: `POST /api/collections/mistake-notebook/export?format=pdf` → 下载 PDF
7. **扩展验证**: 新增单词本 → 只加 `collection.yaml` + `skill.md` → 无需改代码，API+UI 自动出现
8. **兼容验证**: 旧的无 frontmatter 错题文件 → 仍可列表/查看，不报错

---

## 七、扩展性证明

后续新增任何笔记本类型的步骤：

```
1. 在 /public/feclaw/skills/ 下新建目录，放入：
   - collection.yaml  （定义元数据 schema、筛选器、展示字段）
   - skill.md          （告诉 Agent 何时及如何调 collection_add）

2. 更新 INDEX.md（或自动发现）

3. 完成 — 以下自动可用：
   ✅ CRUD API
   ✅ 浏览/筛选/搜索 UI
   ✅ 统计面板
   ✅ 分享链接
   ✅ 打印 / PDF 导出
   ✅ Agent 工具
```

零代码改动。
