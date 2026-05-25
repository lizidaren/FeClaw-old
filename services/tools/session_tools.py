"""
Agent 工具服务 - 对话会话工具
包含会话存档、加载、搜索、摘要、意图分析等
"""

import re
import json
import asyncio
import time
import logging
from datetime import datetime
from typing import Any, Optional
from concurrent.futures import ThreadPoolExecutor

from config import settings
from services.tool_registry import tool
from services.tools.base import AgentToolsServiceBase
from sqlalchemy import or_

logger = logging.getLogger(__name__)


class SessionToolsMixin(AgentToolsServiceBase):
    """对话会话工具 Mixin"""

    # ========== 会话摘要 ==========

    @tool(description="为一段对话生成简洁的摘要", category="agent")
    def generate_summary(self, messages_json: str) -> str:
        """
        生成会话摘要

        Args:
            messages_json: JSON 序列化的消息列表

        Returns:
            生成的摘要字符串
        """
        from services.llm_service import LLMService

        try:
            messages = json.loads(messages_json)
        except Exception:
            return "Error: Invalid messages JSON"

        if not messages:
            return "Error: Empty messages"

        conversation_text = "\n".join([
            f"[{msg.get('role', 'unknown')}]: {msg.get('content', '')[:200]}"
            for msg in messages[-10:]
        ])

        prompt = f"""请为以下对话生成一段简洁的摘要（100字以内）：
- 涵盖主要话题
- 包含关键结论或答案
- 用中文回复

对话内容：
{conversation_text}

摘要："""

        def _run_async_in_thread():
            async def collect_response():
                llm = LLMService()
                full_response = ""
                async for chunk in llm.chat([{"role": "user", "content": prompt}], provider="deepseek"):
                    full_response += chunk
                return full_response.strip()

            return asyncio.run(collect_response())

        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(_run_async_in_thread)
                return future.result(timeout=60)
        except Exception as e:
            return f"Error generating summary: {e}"

    def end_conversation(self, messages_json: str = None, summary: str = None) -> str:
        """
        结束当前会话，自动存档（无参数版本）

        Args:
            messages_json: 消息列表的JSON字符串（可选，后端自动获取）
            summary: 可选的对话摘要（可选，后端自动生成）

        Returns:
            "会话已存档，新会话已开始" 或错误信息
        """
        from models.database import ConversationSession, SessionLocal, WeChatBinding, WeChatMessage
        from services.wechat_service import WeChatService

        try:
            if messages_json is None:
                try:
                    binding = WeChatService().get_binding_by_user(int(self.user_id))
                    if not binding:
                        return "Error: 未找到微信绑定，且未提供 messages_json 参数。Web/API 用户请使用 end_conversation(messages_json=...) 传入消息。"
                except Exception:
                    return "Error: 无法获取消息内容。Web/API 用户请使用 end_conversation(messages_json=...) 传入消息。"

                db = SessionLocal()
                try:
                    db_messages = db.query(WeChatMessage).filter(
                        WeChatMessage.binding_id == binding.id,
                        WeChatMessage.agent_hash == self.agent_hash
                    ).order_by(WeChatMessage.created_at.asc()).all()

                    messages = []
                    for msg in db_messages:
                        if msg.direction == "received" and msg.content and not msg.content.startswith("{"):
                            messages.append({"role": "user", "content": msg.content})
                        elif msg.direction == "sent" and msg.content and not msg.content.startswith("[工具调用]") and not msg.content.startswith("{"):
                            messages.append({"role": "assistant", "content": msg.content})

                    if not messages:
                        return "Error: 没有消息可存档"

                    messages_json = json.dumps(messages)
                finally:
                    db.close()

            try:
                messages = json.loads(messages_json)
                if not isinstance(messages, list):
                    return "Error: messages_json 必须是消息列表"
            except json.JSONDecodeError:
                return "Error: messages_json 不是有效的JSON格式"

            import uuid
            session_id = str(uuid.uuid4())[:16]

            if not summary:
                summary = "生成中..."
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(self._generate_summary_async(session_id, messages_json))
                else:
                    if running_loop.is_running():
                        asyncio.ensure_future(self._generate_summary_async(session_id, messages_json))
                    else:
                        running_loop.run_until_complete(self._generate_summary_async(session_id, messages_json))

            topic = self._extract_topic(messages)
            message_count = len(messages)
            token_count = self._estimate_tokens(messages_json)

            db = SessionLocal()
            try:
                session = ConversationSession(
                    session_id=session_id,
                    user_id=int(self.user_id),
                    agent_hash=self.agent_hash,
                    messages=messages_json,
                    summary=summary if summary else None,
                    topic=topic,
                    importance=3,
                    message_count=message_count,
                    token_count=token_count,
                    is_archived=False
                )
                db.add(session)

                binding = WeChatService().get_binding_by_user(int(self.user_id))
                if binding:
                    db_binding = db.query(WeChatBinding).filter(WeChatBinding.id == binding.id).first()
                    if db_binding:
                        db_binding.session_reset_at = datetime.utcnow()

                    deleted_count = db.query(WeChatMessage).filter(
                        WeChatMessage.binding_id == binding.id,
                        WeChatMessage.agent_hash == self.agent_hash
                    ).delete()
                    logger.info(f"[AgentTools] Archived {deleted_count} WeChatMessage records for agent {self.agent_hash}, session_reset_at updated")

                db.commit()

                return "会话已存档，新会话已开始"
            finally:
                db.close()
        except Exception as e:
            return f"Error: 保存会话失败: {e}"

    async def _generate_summary_async(self, session_id: str, messages_json: str):
        """后台异步生成摘要"""
        from models.database import SessionLocal, ConversationSession

        try:
            loop = asyncio.get_event_loop()
            summary = await loop.run_in_executor(
                None,
                lambda: self._generate_summary_sync(messages_json)
            )

            db = SessionLocal()
            try:
                session = db.query(ConversationSession).filter(
                    ConversationSession.session_id == session_id
                ).first()
                if session:
                    session.summary = summary
                    db.commit()
                    logger.info(f"[AgentTools] Summary generated for session {session_id}")

                    # 摘要生成后立即向量化，存入 Agent 记忆索引
                    try:
                        from services.vector_search_service import VectorSearchService
                        _vs = VectorSearchService(agent_hash=self.agent_hash)
                        _key = f"conv-{session_id}-{int(time.time())}"
                        await _vs.index_text(
                            key=_key,
                            text=summary,
                            index=f"idx-{self.agent_hash}-conv",
                            metadata={
                                "session_id": session_id,
                                "summary": summary[:100],
                                "timestamp": str(datetime.now()),
                            }
                        )
                        logger.info(f"[AgentTools] Vectorized summary for session {session_id} → {_key}")
                    except Exception:
                        pass  # 向量化失败不影响摘要生成
            finally:
                db.close()
        except Exception as e:
            logger.error(f"[AgentTools] Failed to generate summary: {e}")

    def _generate_summary_sync(self, messages_json: str) -> str:
        """同步生成摘要（两级策略：Qwen Flash 判断价值 → 高价值用 DeepSeek 详细摘要）"""
        import httpx

        try:
            messages = json.loads(messages_json)
        except Exception:
            return "Error: Invalid JSON"

        if not messages:
            return "空会话"

        conversation_text = "\n".join([
            f"[{msg.get('role', 'unknown')}]: {msg.get('content', '')[:200]}"
            for msg in messages[-10:]
        ])

        # Step 1: Qwen Flash 快速判断价值 + 生成摘要
        qwen_prompt = f"""分析以下对话，输出JSON格式摘要和判断。

{{
  "summary": "30-50字中文摘要",
  "value": "high或low"
}}

判断标准：
- high: 有实质信息/问题解答/技术讨论/数据分析/具体请求
- low: 仅打招呼/简单确认/仅开启新会话/纯图片无文字

注意：
- 不要过度自信，不确定时选low
- 就算问题简单（如"今天股票多少"），只要有实质信息需求就算high
- 摘要必须包含具体的关键信息

对话：
{conversation_text}

JSON："""

        qwen_api_key = os.getenv("QWEN_API_KEY", "")
        if not qwen_api_key:
            qwen_api_key = "sk-350794ee23df4d5ebbb3c5c7f166d6fe"  # fallback

        quick_summary = ""
        value = "high"
        try:
            resp = httpx.post(
                "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                headers={"Authorization": f"Bearer {qwen_api_key}", "Content-Type": "application/json"},
                json={
                    "model": "qwen3.6-flash",
                    "messages": [{"role": "user", "content": qwen_prompt}],
                    "thinking": {"type": "disabled"},
                },
                timeout=15.0,
            )
            resp.raise_for_status()
            qwen_content = resp.json()["choices"][0]["message"]["content"]

            # 解析 JSON
            try:
                result = json.loads(qwen_content.strip())
            except json.JSONDecodeError:
                match = re.search(r'\{[^}]*"summary"[^}]*"value"[^}]*\}', qwen_content, re.DOTALL)
                if match:
                    result = json.loads(match.group())
                else:
                    result = {"summary": qwen_content.strip()[:100], "value": "low"}

            quick_summary = result.get("summary", qwen_content.strip()[:100]).strip()
            value = result.get("value", "low")

        except Exception as e:
            # Qwen 失败时降级到 DeepSeek
            logger.warning(f"[AgentTools] Qwen Flash summary failed, fallback to DeepSeek: {e}")
            quick_summary = ""
            value = "high"

        # Step 2: 高价值 → DeepSeek 详细摘要（含用户原话）
        if value == "high":
            deepseek_prompt = f"""为以下对话生成一段精炼的摘要。按这个格式：

## 话题
[对话核心话题]

## 用户
[用引号保留用户关键原话，如用户问"此楼有几层"就写"此楼有几层"]

## 关键信息
[助手回答的结论、关键数据、决策]

注意：用户的原话尽量保留原文，这对后续搜索至关重要。

对话：
{conversation_text}"""
            try:
                resp = httpx.post(
                    "https://api.deepseek.com/chat/completions",
                    headers={
                        "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": "deepseek-v4-flash",
                        "messages": [{"role": "user", "content": deepseek_prompt}],
                        "thinking": {"type": "disabled"},
                    },
                    timeout=30.0,
                )
                resp.raise_for_status()
                data = resp.json()
                detail = data["choices"][0]["message"]["content"].strip()

                # Step 3: 反思式校验（仅 high 价值）
                review_prompt = f"""检查以下对话摘要是否准确反映原始对话内容。

对话：
{conversation_text}

生成的摘要：
{detail}

请检查：
1. 摘要中是否有错误或幻觉？
2. 是否有重要信息被遗漏？
3. 是否有主观推断被当作事实陈述？

如果无误，回复"✅ 通过"
如果有误，回复正确的摘要（用中文，200字以内）"""

                try:
                    review_resp = httpx.post(
                        "https://api.deepseek.com/chat/completions",
                        headers={
                            "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "model": "deepseek-v4-flash",
                            "messages": [{"role": "user", "content": review_prompt}],
                            "thinking": {"type": "disabled"},
                        },
                        timeout=15.0,
                    )
                    review_resp.raise_for_status()
                    review_result = review_resp.json()["choices"][0]["message"]["content"].strip()
                    if "通过" in review_result:
                        return detail  # 通过，用原摘要
                    else:
                        return review_result[:500]  # 反思修正版本
                except Exception:
                    return detail  # 反思失败时用原摘要
            except Exception as e:
                # DeepSeek 失败时回退到 Qwen 的摘要
                logger.warning(f"[AgentTools] DeepSeek summary failed, fallback to Qwen: {e}")
                return quick_summary[:100] if quick_summary else "Error: 摘要生成失败"
        else:
            return quick_summary[:100]

    def _extract_topic(self, messages: list) -> str:
        """
        从消息中提取话题标签（简单关键词检测）
        """
        text = " ".join([
            msg.get("content", "")[:500]
            for msg in messages[-5:]
        ]).lower()

        if any(k in text for k in ["数学", "math", "计算", "方程", "函数", "几何"]):
            return "math"
        elif any(k in text for k in ["编程", "code", "python", "代码", "程序", "bug", "debug"]):
            return "programming"
        elif any(k in text for k in ["英语", "english", "单词", "vocabulary"]):
            return "english"
        elif any(k in text for k in ["物理", "physics", "力学", "电磁"]):
            return "physics"
        elif any(k in text for k in ["日记", "day", "今天", "日常", "生活"]):
            return "daily"
        else:
            return "general"

    def _estimate_tokens(self, messages_json: str) -> int:
        """
        估算消息的token数量（1 token ≈ 2 chars）
        """
        return len(messages_json) // 2

    @tool(description="列出用户的历史会话，包含话题和摘要信息", category="agent")
    def list_conversations(self) -> str:
        """
        列出当前用户的所有保存的对话会话

        Returns:
            会话列表
        """
        from models.database import ConversationSession, SessionLocal

        try:
            db = SessionLocal()
            try:
                sessions = db.query(ConversationSession).filter(
                    ConversationSession.user_id == int(self.user_id)
                ).order_by(ConversationSession.updated_at.desc()).limit(20).all()

                if not sessions:
                    return "（无保存的对话）"

                lines = []
                for s in sessions:
                    summary = s.summary[:40] + "..." if s.summary and len(s.summary) > 40 else (s.summary or "")
                    from datetime import timedelta
                    if s.updated_at:
                        local_time = s.updated_at + timedelta(hours=8)
                        time_str = local_time.strftime('%Y-%m-%d %H:%M')
                    else:
                        time_str = "未知时间"
                    lines.append(f"[{s.session_id}] {time_str} (UTC+8): {summary}")
                return "\n".join(lines)
            finally:
                db.close()
        except Exception as e:
            return f"Error: 查询会话失败: {e}"

    @tool(description="加载指定会话ID的历史对话上下文", category="agent")
    def load_conversation(self, session_id: str) -> str:
        """
        根据会话ID加载对话

        Args:
            session_id: 会话ID

        Returns:
            友好的对话摘要形式，便于 Agent 理解历史上下文
        """
        from models.database import ConversationSession, SessionLocal

        try:
            db = SessionLocal()
            try:
                session = db.query(ConversationSession).filter(
                    ConversationSession.session_id == session_id,
                    ConversationSession.user_id == int(self.user_id)
                ).first()

                if not session:
                    return "Error: 会话不存在或无权访问"

                session.updated_at = datetime.utcnow()
                db.commit()

                try:
                    messages = json.loads(session.messages)
                except (json.JSONDecodeError, TypeError):
                    return f"【历史对话】\n\n{session.messages}"

                result = "【历史对话】\n\n"

                max_messages = 20
                if len(messages) > max_messages:
                    result += f"（共 {len(messages)} 条消息，显示最近 {max_messages} 条）\n\n"
                    messages = messages[-max_messages:]

                for msg in messages:
                    role = msg.get("role", "unknown")
                    content = msg.get("content", "")

                    if role == "user":
                        role_label = "👤 用户"
                    elif role == "assistant":
                        role_label = "🤖 助手"
                    else:
                        role_label = f"📋 {role}"

                    if len(content) > 500:
                        content = content[:500] + "...（内容过长已截断）"

                    result += f"{role_label}：{content}\n\n"
                    result += "---\n\n"

                total_messages = len(messages)
                date_str = session.updated_at.strftime('%Y-%m-%d %H:%M') if session.updated_at else '未知'
                result += f"📊 共 {total_messages} 条消息 | 最后更新：{date_str}"

                if session.topic:
                    result += f" | 话题：{session.topic}"

                result += "\n\n💡 你可以基于这些历史上下文继续对话。"

                return result
            finally:
                db.close()
        except Exception as e:
            return f"Error: 恢复会话失败: {e}"

    @tool(description="搜索历史会话，根据关键词查找相关的会话记录", category="agent")
    def search_sessions(self, query: str) -> str:
        """
        搜索历史会话

        Args:
            query: 搜索关键词，可以是话题、摘要内容等

        Returns:
            匹配到的会话列表
        """
        from models.database import ConversationSession, SessionLocal

        if not query or len(query.strip()) < 2:
            return "Error: 搜索关键词至少需要2个字符"

        query = query.strip()
        db = SessionLocal()
        try:
            sessions = db.query(ConversationSession).filter(
                ConversationSession.user_id == self.user_id,
                ConversationSession.is_archived == False,
                or_(
                    ConversationSession.summary.ilike(f"%{query}%"),
                    ConversationSession.topic.ilike(f"%{query}%"),
                    ConversationSession.messages.ilike(f"%{query}%")
                )
            ).order_by(ConversationSession.updated_at.desc()).limit(10).all()

            if not sessions:
                return f"没有找到包含 '{query}' 的会话"

            result = f"找到 {len(sessions)} 个相关会话：\n\n"
            for s in sessions:
                date = s.updated_at.strftime('%Y-%m-%d %H:%M') if s.updated_at else '未知'
                topic = s.topic or '未分类'
                summary = s.summary[:60] + "..." if s.summary and len(s.summary) > 60 else (s.summary or '无摘要')
                result += f"━━━━━━━━━━━━━━━━━━━━\n"
                result += f"ID: {s.session_id}\n"
                result += f"话题: {topic} | 日期: {date}\n"
                result += f"摘要: {summary}\n"
                result += f"消息数: {s.message_count or 0}\n"

            result += "\n输入 load_conversation(session_id='xxx') 可以加载指定会话"
            return result
        finally:
            db.close()

    # ========== 意图分析 ==========

    @tool(description="自动分析用户输入并在需要时建议加载相关会话（内部使用）", category="agent")
    def auto_suggest_session(self, user_input: str) -> str:
        """
        自动分析用户意图并建议加载相关会话

        Args:
            user_input: 用户当前输入

        Returns:
            如果应该加载会话，返回 JSON；否则返回空字符串
        """
        intent_result = self.analyze_intent(user_input)

        try:
            intent_data = json.loads(intent_result)
        except Exception:
            return ""

        intent = intent_data.get("intent", "")
        confidence = intent_data.get("confidence", 0)
        related_session_id = intent_data.get("related_session_id")

        if intent != "continue_topic" or confidence < 0.7 or not related_session_id:
            return ""

        auto_load = self._get_config("session.auto_load", "true").lower() == "true"

        return json.dumps({
            "action": "load",
            "session_id": related_session_id,
            "auto": auto_load,
            "reason": intent_data.get("reason", "")
        })

    def analyze_intent(self, user_input: str) -> str:
        """
        分析用户意图：是否想继续某个之前的会话

        Args:
            user_input: 用户当前输入

        Returns:
            JSON格式的意图分析结果
        """
        from models.database import ConversationSession, SessionLocal
        from services.llm_service import LLMService

        if not user_input or len(user_input.strip()) < 3:
            return json.dumps({"intent": "unclear", "confidence": 0, "related_session_id": None, "reason": "输入太短"})

        user_input = user_input.strip()
        db = SessionLocal()
        try:
            recent_sessions = db.query(ConversationSession).filter(
                ConversationSession.user_id == self.user_id,
                ConversationSession.is_archived == False
            ).order_by(ConversationSession.updated_at.desc()).limit(5).all()

            if not recent_sessions:
                return json.dumps({"intent": "new_topic", "confidence": 1.0, "related_session_id": None, "reason": "没有历史会话"})

            session_contexts = []
            for s in recent_sessions:
                topic = s.topic or '未分类'
                summary = s.summary or '无摘要'
                session_contexts.append(f"- session_id: {s.session_id}, topic: {topic}, summary: {summary}")

            context_text = "\n".join(session_contexts)

            prompt = f"""你是一个意图分析助手。用户当前输入："{user_input}"

参考的历史会话：
{context_text}

请分析用户是否想继续某个之前的会话，还是想开启一个新话题。

分析标准：
- 如果用户明确提到之前讨论的内容、引用之前的话题关键词、使用"继续"、"之前"、"那个"等词汇 → continue_topic
- 如果用户提到具体的session_id → continue_topic
- 如果用户明显在问新问题、与之前话题无关 → new_topic
- 意图不明确 → unclear

请返回JSON格式（不带markdown代码块）：
{{"intent": "continue_topic|new_topic|unclear", "confidence": 0.0-1.0, "related_session_id": "如果intent是continue_topic，填入最相关的session_id，否则填null", "reason": "分析理由（简短中文）"}}
"""

            llm = LLMService()

            def _run_async_in_thread():
                async def collect():
                    result = ""
                    async for chunk in llm.chat([{"role": "user", "content": prompt}], provider="deepseek"):
                        result += chunk
                    return result.strip()

                return asyncio.run(collect())

            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(_run_async_in_thread)
                    return future.result(timeout=30)
            except Exception as e:
                return json.dumps({"intent": "error", "confidence": 0, "related_session_id": None, "reason": str(e)})
        finally:
            db.close()
