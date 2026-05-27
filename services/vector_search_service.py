"""
向量搜索服务
- Embedding: Qwen3 text-embedding-v4 (1024d) via DashScope OpenAI 兼容接口
- 存储: COS 向量存储桶 CosVectorsClient

DNS 说明:
  WSL 下 Python socket 无法解析 custom DNS 域名 (vectors.ap-guangzhou.coslake.com)，
  通过 patch socket.getaddrinfo 将域名映射到 IP 222.79.123.48 解决。
"""

import asyncio
import functools
import logging
import os
import socket
from typing import List, Optional

import httpx

from config import settings

logger = logging.getLogger(__name__)

# 向量存储桶名称
VECTOR_BUCKET = "firstentrance-gzvec-1257148458"
# 向量维度
VECTOR_DIMENSION = 1024
# COS 向量存储域名 & IP（WSL DNS 兜底）
VECTOR_ENDPOINT = "vectors.ap-guangzhou.coslake.com"
VECTOR_ENDPOINT_SUFFIX = "." + VECTOR_ENDPOINT
VECTOR_IP = "222.79.123.48"
# Embedding API
EMBEDDING_API_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
EMBEDDING_MODEL = "text-embedding-v4"
# Embedding 限制
MAX_BATCH_SIZE = 10
MAX_TOKENS = 8000
MAX_RETRIES = 3
RETRY_DELAY = 1.0
# 文本 token 估算：保守取 1 token ≈ 2 chars
CHARS_PER_TOKEN = 2
MAX_CHARS = MAX_TOKENS * CHARS_PER_TOKEN


class VectorSearchService:
    """向量搜索服务"""

    _dns_patched = False

    def __init__(self, agent_hash: str = None):
        self.agent_hash = agent_hash
        self._client = None
        self._patch_dns()

    # ----- DNS -----

    @classmethod
    def _patch_dns(cls):
        """patch socket.getaddrinfo 以解决 WSL DNS 解析失败问题

        httpcore 传入的 host 可能是 bytes（如 b'dashscope.aliyuncs.com'），
        需先 decode 再比较。
        """
        if cls._dns_patched:
            return

        # Only needed on WSL — skip on native Linux/macOS
        import platform
        if "microsoft" not in platform.uname().release.lower():
            cls._dns_patched = True
            return

        original_getaddrinfo = socket.getaddrinfo

        @functools.wraps(original_getaddrinfo)
        def patched_getaddrinfo(host, port, family=0, type_=0, proto=0, flags=0):
            if host is not None:
                host_str = host.decode() if isinstance(host, bytes) else host
                if host_str == VECTOR_ENDPOINT or host_str.endswith(VECTOR_ENDPOINT_SUFFIX):
                    host = VECTOR_IP
            return original_getaddrinfo(host, port, family, type_, proto, flags)

        socket.getaddrinfo = patched_getaddrinfo
        cls._dns_patched = True
        logger.info("DNS patched: *%s -> %s", VECTOR_ENDPOINT_SUFFIX, VECTOR_IP)

    # ----- COS Client -----

    def _get_client(self):
        """懒加载 COS Vector Client"""
        if self._client is not None:
            return self._client

        from qcloud_cos import CosConfig, CosVectorsClient

        config = CosConfig(
            Region="ap-guangzhou",
            SecretId=settings.TENCENT_COS_SECRET_ID,
            SecretKey=settings.TENCENT_COS_SECRET_KEY,
            Endpoint=VECTOR_ENDPOINT,
            Scheme="https",
        )
        self._client = CosVectorsClient(config)
        return self._client

    def _get_index_name(self, prefix: str) -> str:
        """生成 index 名: idx-{agent_hash}-{prefix} 或 idx-{prefix}"""
        if self.agent_hash:
            return f"idx-{self.agent_hash}-{prefix}"
        return f"idx-{prefix}"

    def _ensure_index(self, index: str):
        """确保 index 存在，不存在则自动创建（1024d, float32, cosine）"""
        try:
            client = self._get_client()
            _, data = client.get_index(Bucket=VECTOR_BUCKET, Index=index)
            if data and isinstance(data, dict) and "indexName" in data:
                return  # 已存在
        except Exception as e:
            if "not found" in str(e).lower():
                pass  # index 不存在，后面创建
            else:
                logger.warning(f"_ensure_index check_index failed: {e}")
                return  # 其他错误直接返回

        try:
            client = self._get_client()
            client.create_index(
                Bucket=VECTOR_BUCKET,
                Index=index,
                DataType="float32",
                Dimension=VECTOR_DIMENSION,
                DistanceMetric="cosine",
            )
            logger.info("Created index %s", index)
        except Exception as e:
            logger.warning("create_index %s failed: %s", index, e)

    # ----- Embedding -----

    async def _call_embedding_api(self, texts: List[str]) -> Optional[List[List[float]]]:
        """调用 DashScope Embedding API（同步 httpx，最大 10 条/批）"""
        api_key = settings.QWEN_API_KEY or os.getenv("QWEN_API_KEY")
        if not api_key:
            logger.error("QWEN_API_KEY not configured")
            return None

        for attempt in range(MAX_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    resp = await client.post(
                        EMBEDDING_API_URL,
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": EMBEDDING_MODEL,
                            "input": texts,
                            "dimensions": VECTOR_DIMENSION,
                        },
                    )

                    if resp.status_code == 429:
                        if attempt < MAX_RETRIES - 1:
                            logger.warning("Embedding API 429, retrying in %.1fs", RETRY_DELAY)
                            await asyncio.sleep(RETRY_DELAY)
                            continue
                        logger.error("Embedding API 429, exhausted retries")
                        return None

                    resp.raise_for_status()
                    data = resp.json()

                    embeddings = [item.get("embedding", []) for item in data.get("data", [])]
                    if not embeddings:
                        logger.error("Empty embedding response data")
                        return None
                    return embeddings

            except Exception as e:
                logger.warning("Embedding API call failed (attempt %d/%d): %s", attempt + 1, MAX_RETRIES, e)
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(RETRY_DELAY)
                else:
                    logger.error("Embedding API exhausted retries")
                    return None

        return None

    async def embed(self, text: str) -> List[float]:
        """单条文本 → 1024d 向量"""
        if len(text) > MAX_CHARS:
            text = text[:MAX_CHARS]

        result = await self._call_embedding_api([text])
        return result[0] if result else []

    async def embed_batch(self, texts: List[str]) -> List[List[float]]:
        """批量向量化（最多 10 条一批）"""
        all_embeddings: List[List[float]] = []

        for i in range(0, len(texts), MAX_BATCH_SIZE):
            batch = texts[i:i + MAX_BATCH_SIZE]
            batch = [t[:MAX_CHARS] if len(t) > MAX_CHARS else t for t in batch]

            result = await self._call_embedding_api(batch)
            if result:
                all_embeddings.extend(result)
            else:
                all_embeddings.extend([[] for _ in batch])

        return all_embeddings

    # ----- Search -----

    async def search(self, query: str, index: str = None, top_k: int = 5) -> List[dict]:
        """搜索相似内容

        1. embed(query) → vec
        2. 确定搜索哪些 index
           - 指定 index 则搜指定 index
           - 有 agent_hash：搜 idx-{hash}-kb + idx-public-kb
           - 无 agent_hash：搜 idx-public-kb
        3. COS query_vectors() 搜索
        4. 按 score 降序返回 top_k
        """
        vec = await self.embed(query)
        if not vec:
            logger.warning("embed() returned empty vector for query=%r", query[:60])
            return []

        # 确定搜索 index 列表
        if index:
            indexes = [index]
        else:
            indexes = []
            if self.agent_hash:
                indexes.append(self._get_index_name("kb"))
                indexes.append(self._get_index_name("conv"))
            indexes.append("idx-public-kb")

        # 并行搜索所有 index
        tasks = [self._query_index(vec, idx, top_k) for idx in indexes]
        results_list = await asyncio.gather(*tasks)

        # 合并、标记来源、加权、排序、截断
        source_map = {
            self._get_index_name("kb"): "knowledge_base",
            self._get_index_name("conv"): "conversation_memory",
            "idx-public-kb": "public_knowledge",
        }
        merged = []
        for idx, results in zip(indexes, results_list):
            source = source_map.get(idx, "unknown")
            for r in results:
                r["source"] = source
                # 根据来源加权
                if source == "public_knowledge":
                    r["score"] = min(1.0, r["score"] * 1.1)
                elif source == "conversation_memory":
                    r["score"] = r["score"] * 0.9
                merged.append(r)
        merged.sort(key=lambda x: x.get("score", 0), reverse=True)
        return merged[:top_k]

    async def search_memory(self, query: str, top_k: int = 3) -> List[dict]:
        """搜索 Agent 对话记忆（仅当有 agent_hash）"""
        if not self.agent_hash:
            return []

        vec = await self.embed(query)
        if not vec:
            return []

        idx = self._get_index_name("conv")
        return await self._query_index(vec, idx, top_k)

    async def _query_index(self, vec: List[float], index: str, top_k: int) -> List[dict]:
        """对单个 index 执行向量查询"""
        try:
            client = self._get_client()
            # COS SDK 是同步的，用线程包装避免阻塞事件循环
            resp_headers, resp_data = await asyncio.to_thread(
                client.query_vectors,
                Bucket=VECTOR_BUCKET,
                Index=index,
                QueryVector={"float32": vec},
                TopK=top_k,
                ReturnDistance=True,
                ReturnMetaData=True,
            )
            return self._parse_query_response(resp_data)
        except Exception as e:
            logger.error("COS query_vectors failed on index %s: %s", index, e)
            return []

    # ----- Index -----

    async def index_text(self, key: str, text: str, index: str, metadata: dict = None):
        """索引一条文本"""
        vec = await self.embed(text)
        if not vec:
            logger.warning("embed() empty for key=%s, skip index", key)
            return

        await self.index_batch([{"key": key, "text": text, "metadata": metadata or {}}], index)

    async def index_batch(self, items: List[dict], index: str):
        """批量索引多条 [{key, text, metadata}]"""
        texts = [item["text"] for item in items]
        vectors = await self.embed_batch(texts)

        cos_vectors = []
        for item, vec in zip(items, vectors):
            if not vec:
                continue
            meta = dict(item.get("metadata", {}))
            if "text" not in meta:
                meta["text"] = item["text"]
            cos_vectors.append({
                "key": item["key"],
                "data": {"float32": vec},
                "metadata": meta,
            })

        if not cos_vectors:
            return

        # 确保 index 存在
        await asyncio.to_thread(self._ensure_index, index)

        try:
            client = self._get_client()
            await asyncio.to_thread(
                client.put_vectors,
                Bucket=VECTOR_BUCKET,
                Index=index,
                Vectors=cos_vectors,
            )
            logger.info("Indexed %d vectors to %s", len(cos_vectors), index)
        except Exception as e:
            logger.error("COS put_vectors failed on index %s: %s", index, e)

    # ----- Delete -----

    async def delete(self, keys: List[str], index: str):
        """删除向量数据"""
        if not keys:
            return
        try:
            client = self._get_client()
            await asyncio.to_thread(
                client.delete_vectors,
                Bucket=VECTOR_BUCKET,
                Index=index,
                Keys=keys,
            )
            logger.info("Deleted %d vectors from %s", len(keys), index)
        except Exception as e:
            logger.error("COS delete_vectors failed on index %s: %s", index, e)

    # ----- Response Parsing -----

    def _parse_query_response(self, resp_data) -> List[dict]:
        """解析 COS query_vectors 的响应

        入参: {vectors: [{key, distance, metadata}]}
        返回: [{key, score(1-distance), metadata}]
        """
        if not resp_data or not isinstance(resp_data, dict):
            return []

        vectors = resp_data.get("vectors", [])
        results = []
        for v in vectors:
            results.append({
                "key": v.get("key", ""),
                "score": max(0.0, min(1.0, 1.0 - v.get("distance", 0))),
                "metadata": v.get("metadata", {}),
            })
        return results
