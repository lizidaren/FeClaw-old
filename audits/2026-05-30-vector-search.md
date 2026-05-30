# 知识库向量搜索系统 — 审计报告

审计日期：2026-05-30

## 审计范围

| 文件 | 角色 |
|------|------|
| `services/vector_search_service.py` | 核心向量搜索、嵌入、COS 向量桶交互 |
| `services/embedding_service.py` | 嵌入服务封装 |
| `services/rerank_service.py` | Qwen3-Rerank 重排序 |
| `services/search_service.py` | 多引擎 Web 搜索 |
| `services/vfs_markdown_chunker.py` | Markdown 文档分块 |
| `services/vfs_indexer.py` | VFS 文件自动索引调度 |
| `services/tools/knowledge_tools.py` | Agent 知识库工具 (`knowledge_search`, `knowledge_get`) |
| `services/agent_executor.py` (L208-350, L596-652) | 向量搜索结果注入 Agent 上下文 |
| `services/chat_service.py` (L339-357) | RAG 注入 system prompt |

---

## CRITICAL

### 1. `EmbeddingService.embed_batch` 失败返回零向量导致索引污染

**文件**: `services/embedding_service.py:43-44`

当嵌入 API 调用失败时，返回 `[[0.0] * 1024 for _ in texts]`（全零 1024 维向量）而非空列表。

```python
async def embed_batch(self, texts: List[str]) -> List[List[float]]:
    try:
        return await self._vector_service.embed_batch(texts)
    except Exception as e:
        logger.error(f"[Embedding] embed_batch failed: {e}")
        return [[0.0] * 1024 for _ in texts]  # ← CRITICAL
```

调用方 `VfsIndexer.run()` (vfs_indexer.py:65) 直接将这批向量传给 `vector_service.index_batch()`，后者用 `if not vec: continue` 过滤空向量 — 但**零向量 `[0.0, 0.0, ...]` 是 truthy 的**，不会被过滤。全零向量会被写入 COS 向量索引。后续搜索时零向量与任意查询向量计算 cosine distance 会产生不可预测的相似度分数（cosine distance 在零向量上无定义，行为取决于 COS 实现），导致搜索结果质量严重退化。

**修复方向**: 返回 `[[] for _ in texts]`，使 `index_batch` 的过滤逻辑生效。

---

## HIGH

### 2. `search_public_with_quality` — Agent 自动注入的最关键路径跳过重排序

**文件**: `services/vector_search_service.py:511-588`

`search_public_with_quality` 是 `agent_executor.py:219-224` 中**唯一调用的方法**，用于构建每次 Agent 对话的"相关知识库"注入。但它**从不调用 RerankService**，仅按原始 vector cosine score 排序（L587）。

对比：`search_gaokao`、`search_textbook`、`search_public`、以及 `knowledge_search` 的三条路径都走了"搜索→重排序"流程。这意味着 Agent 看到的上下文质量取决于 cosine similarity 而非经过 Qwen3-Rerank 精排的 relevance — 这是质量差距最显著的路径。

```python
# Line 587 - 仅按原始向量分数排序，无 rerank
all_docs.sort(key=lambda x: x.get("score", 0), reverse=True)
return all_docs[:top_k]
```

**修复方向**: 在返回前调用 `RerankService.rerank()`（参考 `search_public` 和 `search_gaokao` 的实现）。

### 3. `knowledge_get` key 参数路径穿越风险

**文件**: `services/tools/knowledge_tools.py:91`

COS 路径直接从 Agent 传入的 `key` 拼接，无任何校验：

```python
cos_path = f"{SOURCE_PREFIX[source]}/{key}.json"
```

虽然 `key` 理论上来自知识库注入中的受信标注（由 `_build_knowledge_injection` 生成），但 Agent 可以构造任意 key 调用此工具。如果 key 包含 `../` 序列，可穿越到 COS 桶中的其他路径。即使目前 COS 桶权限限制了危害，仍应做输入校验。

**修复方向**: 校验 key 格式（如仅允许 `[a-zA-Z0-9_\-:.]+`），拒绝包含 `./` 或 `\` 的输入。

### 4. `search()` 方法 public_knowledge scoring boost 是死代码

**文件**: `services/vector_search_service.py:282-298`

`source_map` 只包含 `knowledge_base` 和 `conversation_memory` 两种映射。`idx-public-kb` 不在其中，被标记为 `"unknown"`。L292-293 的 `public_knowledge` 分支永远不会匹配：

```python
source_map = {
    self._get_index_name("kb"): "knowledge_base",
    self._get_index_name("conv"): "conversation_memory",
}
# "idx-public-kb" → source_map.get 返回 "unknown"
...
if source == "public_knowledge":   # ← 死代码
    r["score"] = min(1.0, r["score"] * 1.1)
```

**修复方向**: 在 `source_map` 中添加 `"idx-public-kb": "public_knowledge"`，或删除死代码分支。

---

## MEDIUM

### 5. Chunk ID 碰撞 — MD5 仅取前 50 字符 + 截断到 16 hex

**文件**: `services/vfs_markdown_chunker.py:31`

```python
self.chunk_id = hashlib.md5(content[:50].encode()).hexdigest()[:16]
```

两个不同 chunk 如果前 50 个字符相同（如分块边界恰好落在重复段落中），会得到相同的 `chunk_id`。这会导致向量索引中 key 重复（`vfs::{file_path}::{chunk_id}`），后写入的向量覆盖先前的。MD5 截断到 16 hex 字符（64 bits）进一步加剧碰撞概率。

**建议**: 使用 `hashlib.sha256(content.encode()).hexdigest()[:16]` 对完整内容做 hash，或使用 `uuid.uuid4()`。

### 6. `ast.literal_eval` 解析外部元数据 — DoS 风险

**文件**: `services/vector_search_service.py:723-726`

COS 返回的元数据字符串先用 `json.loads` 解析，失败后回退到 `ast.literal_eval`：

```python
try:
    metadata = json.loads(metadata)
except json.JSONDecodeError:
    try:
        import ast
        metadata = ast.literal_eval(metadata)
    except (ValueError, SyntaxError):
        pass
```

`ast.literal_eval` 虽比 `eval()` 安全，但可以构造任意嵌套的 Python 字面量（如 `"[" * 100000 + "]" * 100000`），在解析时消耗大量内存和 CPU。对来自 COS 的外部数据不应使用 `ast.literal_eval`。

**建议**: 解析失败时保留原始字符串或设为空 dict，不做二次解析。

### 7. 共享 HTTP/COS 客户端单例无生命周期管理

**文件**:
- `services/rerank_service.py:14-15` — `_shared_rerank_client`
- `services/tools/knowledge_tools.py:33` — `_COS_CLIENT`

模块级客户端单例在 FastAPI 关闭时不调用 `close()`/`cleanup()`，连接池和 TCP 连接泄漏。

**建议**: 在 main.py 的 lifespan shutdown 阶段调用 `await _shared_rerank_client.aclose()` 和 COS client 清理。

### 8. `chat_service.py` 空字符串向量搜索浪费 API 调用

**文件**: `services/chat_service.py:344`

每次构建 system prompt 时用空字符串 `""` 调用 `vs.search()`：

```python
rag_results = await vs.search("", top_k=3)
```

空字符串的嵌入向量无意义，搜索结果是随机的最近邻居，仅依赖 `score > 0.3` 阈值过滤噪声。既浪费嵌入 API 调用，又返回无实际参考价值的"相关知识库参考"。

**建议**: 如果目标是获取最近索引的文件，应使用专门的索引列表 API 而非空查询向量搜索。

### 9. `_ensure_index` TOCTOU 竞态条件

**文件**: `services/vector_search_service.py:146-171`

先检查 index 是否存在，再创建。两次调用之间其他请求可能已创建同名 index，导致 COS 返回"已存在"错误（被静默吞掉）。

```python
try:
    _, data = client.get_index(Bucket=VECTOR_BUCKET, Index=index)
    if data and isinstance(data, dict) and "indexName" in data:
        return  # 已存在
except Exception as e:
    if "not found" in str(e).lower():
        pass  # 创建
    ...

# ← 这里另一个请求可能已创建同名 index
client.create_index(Bucket=VECTOR_BUCKET, Index=index, ...)
```

**建议**: 直接调用 `create_index`，捕获"已存在"错误并忽略。

---

## LOW

### 10. 搜索方法间大量重复逻辑

`search_gaokao`、`search_textbook`、`search_public`、`search_with_rerank`、以及 `knowledge_search` 中的三条路径都实现了"候选搜索→构建 rerank docs→去重→重排序"的相同流程，但各有微妙的差异（不同的 filter、source 标记、dedup 逻辑）。修改一个路径的行为很容易遗漏其他路径。

**建议**: 提取 `_search_and_rerank(query, indexes, top_k, filters)` 通用方法。

### 11. `source` 字段语义不一致

`source` 字段在不同方法中有不同含义：
- `search()` 中由方法设置（knowledge_base / conversation_memory / unknown）
- `search_gaokao` 中不设置
- `_build_knowledge_injection` 中映射为 `public`/`agent` 供 `knowledge_get` 使用

同一字段在不同调用链上有不同的语义和值空间，增加维护难度。

### 12. 搜索索引缺少管理运维能力

没有 drop index、rebuild index、查看 index 统计信息、版本迁移等运维接口。所有操作依赖 COS 控制台或外部脚本。`search_public_with_quality` 中搜索 14+ 个索引全部硬编码，新增学科需要改代码。

### 13. 自动注入路径与工具路径索引选择策略不一致

**Agent 自动注入路径** (`agent_executor` → `search_public_with_quality`)：搜索全部 9 个学科索引 + trends + gaokao + agent KB/conv，无 Qwen 路由。

**Agent 工具路径** (`knowledge_search` with `index="textbook"`)：通过 `_route_with_qwen` 用 LLM 判断学科范围，按权重分配搜索量。

两条路径使用不同的索引选择策略，可能导致 Agent 在工具调用和自动注入中看到不一致的知识库结果。

---

## 汇总

| 类别 | 问题 | 级别 |
|------|------|------|
| 边界条件 | `embed_batch` 失败返回零向量 — 索引污染 | **CRITICAL** |
| 代码逻辑 | `search_public_with_quality` 跳过重排序 | HIGH |
| 安全性 | `knowledge_get` key 参数无路径校验 | HIGH |
| 代码逻辑 | `search()` public_knowledge boost 死代码 | HIGH |
| 边界条件 | Chunk ID 碰撞导致向量覆盖 | MEDIUM |
| 安全性 | `ast.literal_eval` 解析外部数据 — DoS | MEDIUM |
| 一般实践 | `shared_rerank_client` / `_COS_CLIENT` 生命周期缺失 | MEDIUM |
| 边界条件 | 空字符串向量搜索浪费 API | MEDIUM |
| 边界条件 | `_ensure_index` TOCTOU 竞态 | MEDIUM |
| 配合质量 | 自动注入与工具路径索引策略不一致 | MEDIUM |
| 可扩展性 | 搜索方法间大量重复逻辑 | LOW |
| 代码逻辑 | `source` 字段语义不一致 | LOW |
| 可扩展性 | 索引缺少管理运维能力 | LOW |
