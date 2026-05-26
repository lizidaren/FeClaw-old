# VFS 自动向量化方案设计

> 目标：所有写入 VFS 的 .md/.txt 文件自动异步向量化，实现基于语义搜索的知识库
> 状态：设计方案，待实现

---

## 一、现状

### 现有能力
- **VFS**: 基于 COS 的虚拟文件系统，支持 `echo >`, `touch`, `cat` 等操作
- **向量搜索**: `services/vector_search_service.py` — 使用 Qwen3 text-embedding-v4（1024d，DashScope API），向量存储在 COS bucket `firstentrance-gzvec-1257148458`
- **RAG**: 已有 `vector_search_service.py` 实现了 search() 方法

### 现有痛点
- 向量索引**需要手动触发**，文件写入时不会自动索引
- Agent 对话时 RAG 搜不出东西，因为索引里根本没有内容
- 错题本数据（API 写入的）和 VFS 文件（Agent 手动写的）是两条独立的管线

---

## 二、架构概览

```
            ┌─────────────────────────────────────────┐
            │              VFS write()                 │
            │  (echo, touch, upload, save_config)       │
            └──────────┬──────────────────────────────┘
                       │ 写入成功
                       ▼
            ┌─────────────────────┐
            │    Hooks / 回调      │  ← 新增
            │  (非阻塞 fire-forget) │
            └──────────┬──────────┘
                       │ 检查扩展名 .md / .txt
                       ▼
            ┌─────────────────────┐
            │  Text Chunker        │  ← 新增
            │  Markdown 分块       │
            │  (按 ##/### 标题层级) │
            └──────────┬──────────┘
                       │ 文本块列表
                       ▼
            ┌─────────────────────┐
            │  Embedding Service   │  ← 新增封装层
            │  Qwen3 API 批量嵌入   │
            │  (max_batch=10, 去重) │
            └──────────┬──────────┘
                       │ 向量 List[float]
                       ▼
            ┌─────────────────────┐
            │  VectorStore Client  │  ← 封装现有 COS 存储
            │  upsert() / delete() │    为更清晰的 CRUD
            │  search()            │
            └─────────────────────┘
```

---

## 三、核心流程

### 3.1 文件写入 → 自动索引

```
Agent/用户写文件 (echo / touch / upload)
  → VFS 写入 COS 成功
  → 检查扩展名: .md / .txt?
     → 否: 跳过
     → 是: 异步 fire-and-forget 触发向量化
```

触发向量化的异步任务：

```
1. 从 COS 读取文件全文（cat 或直接 COS get_object）
2. Markdown 分块器按标题层级切块
3. 对每个块去重（检查 COS 向量桶是否已有相同 hash）
4. 批量调用 Qwen3 embedding API
5. 写入 COS 向量存储桶

文件更新时：
  → 重新分块
  → 删除旧向量（按 file_path 删除所有块）
  → 写入新向量

文件删除时：
  → 异步删除该文件所有向量块
```

### 3.2 Agent 对话 → RAG 注入

```
Agent 收到用户消息
  → 提取关键词 / 重写为搜索 query
  → VectorSearchService.search(query, agent_hash)
  → 召回 top-K 相关块（含来源文件路径）
  → 注入到系统提示词 / 工具上下文
  → LLM 参考知识块回答用户
```

### 3.3 错题本场景（原生 VFS 支持）

```
错题 API 写入 VFS（如 /workspace/mistakes/2026-05-26.md）
  → 自动向量化
  → Agent 搜索 "函数求导错题" 时能找到该文件内容
  → 无需额外 API 调用，VFS 本身成为知识库
```

---

## 四、模块设计

### 4.1 VFS Hook（侵入最小化）

在 `VirtualFileSystem` 的 `echo()` 方法和 `touch()` 方法的成功路径末尾添加：

```python
def echo(self, text, path, append=False):
    # ... 现有写入逻辑 ...
    
    # 新增：异步触发向量化
    if self._should_vectorize(path):
        asyncio.create_task(self._async_index_file(path))
    
    return "写入成功"

def _should_vectorize(self, path: str) -> bool:
    """判断文件是否应该自动向量化"""
    ext = os.path.splitext(path)[1].lower()
    return ext in ('.md', '.txt') and not append  # 追加操作暂不触发
```

**为什么选 fire-and-forget：**
- 不阻塞 VFS 写入性能
- 失败不影响文件写入
- 用 `asyncio.create_task` 简单实现，无需额外消息队列

### 4.2 Markdown Chunker（新文件）

```
services/vfs_markdown_chunker.py
```

```
输入: markdown 文本字符串
输出: List[Chunk] = [{id, file_path, heading_hierarchy, content, metadata}]

分块策略:
1. 按 ## (h2) 和 ### (h3) 标题分割
2. 保留标题层级作为上下文（如 "数学 > 导数 > 求导公式"）
3. 块大小限制: ~2000 tokens (≈4000 chars)，超长则按段落切分
4. 无标题的文本整体作为一个块
5. 元数据: file_path, agent_hash, last_modified, heading_path

Chunk 结构:
{
    "chunk_id": "md5(content[:50])",
    "file_path": "/workspace/mistakes/2026-05-26.md",
    "agent_hash": "a1b2",
    "headings": ["数学", "导数"],
    "content": "求导公式: f'(x) = limit...",
    "created_at": "2026-05-26T13:00:00Z",
    "updated_at": "2026-05-26T13:00:00Z"
}
```

### 4.3 Embedding Service（封装层）

```
services/embedding_service.py
```

```python
class EmbeddingService:
    """文本嵌入服务，封装向量化逻辑"""
    
    MODEL = "text-embedding-v4"
    DIMENSION = 1024
    MAX_BATCH = 10
    API_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
    
    async def embed(self, texts: List[str]) -> List[List[float]]:
        """批量文本向量化"""
        # 已有实现: vector_search_service.py 中的 _call_embedding_api()
    
    async def embed_one(self, text: str) -> List[float]:
        """单条向量化"""
```

可以直接复用 `vector_search_service.py` 中的现有 embedding 调用逻辑。

### 4.4 Vector Store（COS 存储封装）

```python
class CosVectorStore:
    """
    基于 COS 的向量存储
    存储结构: vectors/{agent_hash}/{chunk_id}.json
    """
    
    BUCKET = "firstentrance-gzvec-1257148458"
    
    async def upsert(self, agent_hash: str, chunks: List[Chunk], vectors: List[List[float]]):
        """写入或更新向量"""
        for chunk, vector in zip(chunks, vectors):
            key = f"vfs_index/{agent_hash}/{chunk['chunk_id']}.json"
            data = {**chunk, "vector": vector}
            cos_client.put_object(key, json.dumps(data))
    
    async def delete_file_vectors(self, agent_hash: str, file_path: str):
        """删除某个文件的所有向量块"""
        # 遍历 vectors/{agent_hash}/，匹配 file_path 后删除
    
    async def search(self, agent_hash: str, query_vector: List[float], top_k: int = 10) -> List[Chunk]:
        """余弦相似度搜索（已有 VectorSearchService.search() 实现）"""
```

### 4.5 Indexer Scheduler（异步调度器）

```python
class VfsIndexer:
    """VFS 文件自动索引调度器"""
    
    def __init__(self, agent_hash: str, file_path: str):
        self.agent_hash = agent_hash
        self.file_path = file_path
    
    async def run(self):
        """执行索引流程"""
        try:
            # 1. 读取文件内容
            content = await self._read_file()
            
            # 2. Markdown 分块
            chunker = MarkdownChunker()
            chunks = chunker.chunk(content, self.file_path)
            
            # 3. 去重：检查块是否已存在
            chunks = await self._dedup(chunks)
            if not chunks:
                return  # 无新内容
            
            # 4. 批量向量化
            texts = [c["content"] for c in chunks]
            embedder = EmbeddingService()
            vectors = await embedder.embed(texts)
            
            # 5. 存储
            store = CosVectorStore()
            await store.upsert(self.agent_hash, chunks, vectors)
            
            logger.info(f"[VFS Index] 已索引 {len(chunks)} 块: {self.file_path}")
        except Exception as e:
            logger.error(f"[VFS Index] 失败: {self.file_path} - {e}")
```

---

## 五、文件清单

| 文件 | 类型 | 说明 |
|:----|:----|:------|
| `services/vfs_markdown_chunker.py` | 新增 | Markdown 分块器 |
| `services/embedding_service.py` | 新增 | Embedding API 封装 |
| `services/vfs_indexer.py` | 新增 | 自动索引调度器 |
| `services/vfs/vector_store.py` | 新增 | COS 向量存储 CRUD |
| `services/virtual_filesystem.py` | 修改 | echo/touch 成功后加 Hook |
| `services/vector_search_service.py` | 修改/整合 | 复用或迁移到新模块 |
| `services/chat_service.py` | 修改 | RAG 注入步骤 |

---

## 六、关键设计决策

### 6.1 为什么不用 ChromaDB/FAISS 等本地向量库？

| 选择 | 理由 |
|:----|:------|
| ❌ ChromaDB/sentence-transformers | 额外依赖 ~500MB，本地运行慢 |
| ❌ FAISS | 需要重建索引，增删改复杂 |
| ✅ **COS 已有向量桶 + Qwen3 API** | **零额外依赖，与现有架构一致，API 调用费忽略不计** |

### 6.2 为什么不引入消息队列？

VFS 写入本来就是个轻量操作，引入 RabbitMQ/Redis 太重了。用 `asyncio.create_task` fire-and-forget：
- 成功 → 索引完成
- 失败 → 日志记录，不影响写入
- 后续可通过后台 cron 全量重建

### 6.3 追加模式 (>>) 为什么不触发向量化？

追加操作通常是在已有文件末尾加内容，触发向量化会重新索引整个文件。这会导致：
- 性能浪费（大文件每次追加都重做）
- 短期内可以做，但需要增量更新逻辑

**建议方案**：先只支持覆盖写入 `>` 触发索引，追加 `>>` 暂不处理。后续可升级为：
- 追加时只对新追加部分做索引
- 或定时合并增量

### 6.4 文件更新时如何处理旧向量？

```
文件更新触发 → VfsIndexer.run()
  → 先清理: CosVectorStore.delete_file_vectors(agent_hash, file_path)
  → 重新分块 + 嵌入 + 写入
```

### 6.5 文件删除时？

在 `rm` / `rmdir` 命令成功后同样挂 Hook：
```python
if self._should_vectorize(path):
    asyncio.create_task(self._async_delete_file_index(path))
```

---

## 七、RAG 注入设计

### 7.1 搜索时机

Agent 收到用户消息后，在调用 LLM 之前：
1. 判断是否需要搜索（简单问候跳过，复杂问题触发）
2. 生成搜索 query（直接用用户消息，或由轻量模型重写）
3. 搜索向量库
4. 将搜索结果注入提示词

### 7.2 注入格式

```markdown
【知识库参考】
以下内容来自您之前创建的文件，可能与当前问题相关：

📄 来源: /workspace/mistakes/2026-05-26.md > 数学 > 导数
> 求导公式: f'(x) = limit(h→0) [f(x+h) - f(x)] / h
> 常见错误: 忽略链式法则...

📄 来源: /workspace/notes/解析几何.md > 圆锥曲线
> 椭圆标准方程: x²/a² + y²/b² = 1
```

### 7.3 注入策略

| 场景 | 策略 |
|:----|:------|
| 用户明确提问 | 在当前消息基础上搜索 |
| Agent 主动提醒 | 按时间衰减 + 用户常问话题搜索 |
| 错题相关 | 默认搜索最近 7 天的错题记录 |

---

## 八、实施步骤（按优先级）

### Phase 1 — 基础链路（1-2 天）
1. 抽取 `EmbeddingService` 封装类
2. 实现 `VfsMarkdownChunker`
3. 在 VFS `echo()` 成功后加 Hook，触发异步索引
4. 实现 `CosVectorStore.upsert()`

### Phase 2 — 增删改完整性（1 天）
1. 文件更新时删除旧向量
2. 文件删除时清理向量
3. 追加模式支持（可选）
4. `touch` 非新建文件时不触发（只更新 mtime 不更新内容）

### Phase 3 — RAG 注入（1 天）
1. `chat_service.py` 中 `build_system_prompt()` 或 `_build_messages()` 加搜索步骤
2. 搜索结果格式化注入提示词
3. 搜索 query 优化（重写用户问题）

### Phase 4 — 后台维护（0.5 天）
1. 全量重建 cron job（当用户主动要求时）
2. 向量索引健康检查
3. 索引统计（总块数、最后索引时间）

---

## 九、错题本原生支持

目前的错题数据通过 API 写入 VFS 文件（如 `/workspace/mistakes/YYYY-MM-DD.md`），自动向量化后：

**场景：Agent 帮用户复习**

```
用户: "帮我复习一下函数相关的错题"
  → Agent 内部搜索 "函数 错题" → 召回向量
  → 注入系统提示词
  → Agent 根据错题记录出题帮用户复习
```

**不需要额外 API 调用**，VFS 本身就是知识库。

---

## 十、FAQ

**Q: 文件在多个 Agent 间共享时，向量索引怎么管理？**
A: `/workspace/` 是按 agent_hash 隔离的，每个 Agent 只索引自己的文件。`/public/` 文件可以单独建立公共索引，所有 Agent 可搜。

**Q: 如果嵌入 API 调用失败怎么办？**
A: 当前写入不阻塞，失败只记日志。可通过后台 page 查看「未索引文件」列表，手动重试。

**Q: 一个 Agent 有 1000 个 .md 文件，每次写入都要索引整个文件？**
A: 首次写入索引全文件，后续只索引变化部分。对于大文件（>8000 tokens），分块后只重新索引变化的块。

**Q: 搜索的时候，怎么知道哪个块属于哪个文件？**
A: Chunk 结构包含 `file_path` 字段。搜索结果按文件路径分组后呈现。
