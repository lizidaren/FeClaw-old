#!/usr/bin/env python3
"""
知识库工具 - 读取知识库条目完整原文
"""

import json
import logging

from config import settings
from services.tool_registry import tool
from services.tools.base import AgentToolsServiceBase

logger = logging.getLogger(__name__)


# COS 文件桶路径前缀映射
SOURCE_PREFIX = {
    "public": "public/kb",      # 公共知识库（已实现）
    "agent": "feclaw/kb/agent",  # Agent 私有知识库（预留）
    "shared": "feclaw/kb/shared",  # 共享知识库（预留）
}

# 知识库 source 参数 → VectorSearch index 后缀映射
SEARCH_INDEXES = {
    "public": "idx-public-kb",
    "agent": "kb",    # idx-{hash}-kb
    "sessions": "conv",  # idx-{hash}-conv
}


# 模块级缓存 COS 客户端（线程安全，避免每次在线程池重建连接池）
_COS_CLIENT = None
def _get_cos_client():
    global _COS_CLIENT
    if _COS_CLIENT is None:
        from qcloud_cos import CosConfig, CosS3Client
        config = CosConfig(
            Region=settings.TENCENT_COS_REGION,
            SecretId=settings.TENCENT_COS_SECRET_ID,
            SecretKey=settings.TENCENT_COS_SECRET_KEY,
            Scheme="https",
        )
        _COS_CLIENT = CosS3Client(config)
    return _COS_CLIENT


def _smart_crop(text: str, max_head: int = 400, max_tail: int = 300) -> str:
    """智能头尾裁剪：短文本全文保留，长文本截取头+尾"""
    if not text or len(text) <= 600:
        return text
    head_end = text.rfind("\n", 0, max_head)
    if head_end < max_head // 2:
        head_end = max_head
    tail_start = text.find("\n", len(text) - max_tail)
    if tail_start == -1 or tail_start > len(text) - max_tail // 2:
        tail_start = len(text) - max_tail
    return (
        f"{text[:head_end]}\n"
        f"……（中间省略，可使用 knowledge_get 工具查看全文）……\n"
        f"{text[tail_start:]}"
    )


class KnowledgeToolsMixin(AgentToolsServiceBase):
    """知识库工具 Mixin"""

    @tool(
        description="获取知识库条目的完整原文。"
        "当【相关知识库】中的内容被截断或需要查看完整细节时，"
        "调用此工具获取完整正文。参数 key 和 source 来自注入标注。",
        category="knowledge",
    )
    def knowledge_get(self, key: str, source: str = "public") -> str:
        """
        从 COS 文件桶读取知识库条目的完整原文。

        Args:
            key: 知识库条目键名，来自【相关知识库】标注中的 key
            source: 条目来源（"public" | "agent" | "shared"），默认 "public"

        Returns:
            完整原文（带引用头），或错误提示

        :param key: 知识库条目键名（来自【相关知识库】注入标注中的 key）
        :param source: 知识库来源（“public” | “agent” | “shared”），默认 “public”
        """
        if source not in SOURCE_PREFIX:
            return f"错误：未知的知识库来源 '{source}'，可用选项: {', '.join(SOURCE_PREFIX.keys())}"

        cos_path = f"{SOURCE_PREFIX[source]}/{key}.json"

        try:
            client = _get_cos_client()
            resp = client.get_object(
                Bucket=settings.TENCENT_COS_BUCKET,
                Key=cos_path,
            )
            body = resp["Body"].get_raw_stream().read()
            data = json.loads(body)

            text = data.get("text", data.get("content", ""))
            citation = data.get("citation", "")

            if citation:
                return f"{citation}\n\n{text}"
            return text

        except Exception as e:
            logger.warning(
                "knowledge_get failed: key=%s source=%s path=%s error=%s",
                key, source, cos_path, e,
            )
            return f"错误：无法读取知识库条目（key={key}, source={source}），请确认该条目已导入。"

    @tool(
        description="在知识库中搜索与查询相关的内容。"
        "支持搜索范围：public（公共知识库）、sessions（历史会话）、agent（Agent私有知识库）、all（全部）。"
        "返回匹配结果列表，可配合 knowledge_get 或 load_conversation 查看详情。",
        category="knowledge",
    )
    async def knowledge_search(self, query: str, source: str = "public", top_k: int = 5) -> str:
        """
        在知识库中进行语义搜索。

        Args:
            query: 搜索关键词
            source: 搜索范围
                - "public"   公共知识库（默认）
                - "sessions" 历史会话记录
                - "agent"    Agent私有知识库
                - "all"      全部
            top_k: 返回结果数量（默认5，最大10）

        Returns:
            匹配结果列表，每条包含 key、相似度、内容预览

        :param query: 搜索关键词
        :param source: 搜索范围（"public" | "sessions" | "agent" | "all"）
        :param top_k: 返回结果数量
        """
        if not query or len(query.strip()) < 2:
            return "错误：搜索关键词至少需要2个字符"

        if source not in ("public", "sessions", "agent", "all"):
            return f"错误：未知的搜索范围 '{source}'，可用选项: public, sessions, agent, all"

        top_k = min(top_k, 10)
        query = query.strip()

        from services.vector_search_service import VectorSearchService

        vs = VectorSearchService(agent_hash=getattr(self, 'agent_hash', None))

        if source == "public":
            results = await vs.search(query, index="idx-public-kb", top_k=top_k)
            if not results:
                return "公共知识库中未找到匹配结果。"
            return self._format_kb_results(results, "public")

        elif source == "sessions":
            if not vs.agent_hash:
                return "错误：搜索会话需要 Agent 上下文。"
            # 搜索 conv 索引（多取一些用于 session_id 去重）
            results = await vs.search(query, index=f"idx-{vs.agent_hash}-conv", top_k=top_k * 3)
            return self._format_session_results(results)

        elif source == "agent":
            if not vs.agent_hash:
                return "错误：搜索 Agent 私有知识库需要 Agent 上下文。"
            results = await vs.search(query, index=f"idx-{vs.agent_hash}-kb", top_k=top_k)
            if not results:
                return "Agent 私有知识库中未找到匹配结果。"
            return self._format_kb_results(results, "agent")

        elif source == "all":
            results = await vs.search(query, top_k=top_k)
            if not results:
                return "未找到匹配结果。"
            return self._format_kb_results(results, "all")

        return "错误：未知的搜索范围。"

    def _format_kb_results(self, results: list, source_label: str) -> str:
        """格式化知识库搜索结果（public / agent / all）"""
        lines = [f"【知识库搜索结果（{source_label}）】"]
        for i, r in enumerate(results):
            key = r.get("key", "")
            score = r.get("score", 0)
            metadata = r.get("metadata", {})
            text = metadata.get("text", "")
            source = r.get("source", source_label)

            if not text:
                continue

            cropped = _smart_crop(text)
            lines.append(f"")
            lines.append(f"--- 结果 {i + 1} ---")
            lines.append(f"  相似度: {score:.2f}")
            if key:
                lines.append(f"  key: {key}")
            if source:
                lib_map = {"public": "public", "knowledge_base": "agent", "public_knowledge": "public"}
                lib = lib_map.get(source, "public")
                lines.append(f"  source: {lib}")
            lines.append(f"  {cropped}")

        total = len(results)
        lines.append(f"")
        lines.append(f"📊 共返回 {total} 条结果。可使用 knowledge_get(key, source=...) 查看完整内容。")

        return "\n".join(lines)

    def _format_session_results(self, results: list) -> str:
        """格式化会话搜索结果（sessions）"""
        from models.database import ConversationSession, SessionLocal

        # 按 session_id 去重
        session_ids = []
        metadata_map = {}
        for r in results:
            meta = r.get("metadata", {})
            if meta and meta.get("session_id"):
                sid = meta["session_id"]
                if sid not in session_ids:
                    session_ids.append(sid)
                    metadata_map[sid] = {
                        "score": r.get("score", 0),
                        "summary": meta.get("summary", ""),
                    }

        if not session_ids:
            return "未找到匹配的会话记录。"

        try:
            db = SessionLocal()
            try:
                sessions = db.query(ConversationSession).filter(
                    ConversationSession.session_id.in_(session_ids),
                    ConversationSession.user_id == int(self.user_id),
                ).all()

                session_map = {s.session_id: s for s in sessions}
                ordered = [(sid, metadata_map[sid]) for sid in session_ids if sid in session_map]

                if not ordered:
                    return "未找到匹配的会话记录（无权限访问）。"

                lines = ["【会话搜索结果】"]
                for sid, meta in ordered:
                    s = session_map[sid]
                    summary = meta.get("summary", "") or "（无摘要）"
                    topic = s.topic or "（无标题）"
                    msg_count = len(json.loads(s.messages)) if s.messages else 0
                    date_str = s.updated_at.strftime("%Y-%m-%d %H:%M") if s.updated_at else "未知"

                    lines.append(f"")
                    lines.append(f"--- 会话 ---")
                    lines.append(f"  相似度: {meta['score']:.2f}")
                    lines.append(f"  session_id: {sid}")
                    lines.append(f"  话题: {topic}")
                    lines.append(f"  摘要: {summary[:200]}{"…" if len(summary) > 200 else ""}")
                    lines.append(f"  消息数: {msg_count} | 最后更新: {date_str}")

                lines.append(f"")
                lines.append(f"📊 共找到 {len(ordered)} 个匹配会话。可使用 load_conversation(session_id) 查看完整对话。")

                return "\n".join(lines)
            finally:
                db.close()
        except Exception as e:
            logger.warning(f"_format_session_results failed: {e}")
            return f"错误：读取会话记录失败: {e}"
