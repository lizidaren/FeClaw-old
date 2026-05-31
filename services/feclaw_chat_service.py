"""
FeClaw 聊天服务 - ChatService 的 Web 适配层

职责：
- 会话管理（数据库 CRUD）
- 将 ChatService 事件流转换为 SSE 格式
- 图片处理（保存到 VFS，通知 Agent）
- 不重复实现聊天逻辑，调用统一的 ChatService
"""
import json
import base64
import time
import logging
import asyncio
from datetime import datetime
from typing import AsyncGenerator, Optional
from sqlalchemy.orm import Session

import httpx

from models.database import ConversationSession
from models.chat import ChatEventType
from config import settings
from services.chat_service import ChatService
from services.virtual_filesystem import VirtualFileSystem
from services.storage_service import StorageService
from services.vfs_image_dedup import VFSImageDeduplicationService

# 渠道定义
CHANNEL_WECHAT = "wechat"
CHANNEL_WEB = "web"

logger = logging.getLogger(__name__)


async def _download_and_save_image_to_vfs(image_url: str, user_id: int, agent_hash: str = None) -> Optional[str]:
    """
    保存图片到 Agent VFS 工作区（与微信端共用相同逻辑）

    Args:
        image_url: 图片 URL 或 data:image/...;base64,... URI
        user_id: 用户 ID（用于去重回退）
        agent_hash: Agent hash（用于确定存储路径）

    Returns:
        VFS 文件路径，失败返回 None
    """
    if not image_url:
        return None

    try:
        # 处理 data URI 或直接 URL
        if image_url.startswith('data:'):
            # data:image/png;base64,... 格式
            header, data = image_url.split(',', 1)
            image_bytes = base64.b64decode(data)
        else:
            # 下载 URL
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(image_url)
                response.raise_for_status()
                image_bytes = response.content

        # 🔄 图片去重检查
        dedup = VFSImageDeduplicationService(user_id=str(user_id), agent_hash=agent_hash)
        existing_path = dedup.find_duplicate(image_bytes)
        if existing_path:
            # 图片已存在，直接复用
            logger.info(f"[FeClaw] Image deduplicated: reusing {existing_path}")
            return existing_path

        # 生成文件名
        timestamp = int(time.time() * 1000)
        filename = f"temp_{timestamp}.png"
        vfs_path = f"/workspace/images/{filename}"

        # 写入文件
        storage = StorageService()
        if agent_hash:
            abs_key = f"feclaw/agents/{agent_hash}/workspace/images/{filename}"
        else:
            abs_key = f"feclaw/user_workspaces/{user_id}/workspace/images/{filename}"
        storage.upload_file(
            file_bytes=image_bytes,
            key=abs_key
        )

        # 注册图片到去重清单
        dedup.register_image(vfs_path, image_bytes)

        logger.info(f"[FeClaw] Saved image to VFS: {vfs_path}")
        return vfs_path

    except Exception as e:
        logger.warning(f"[FeClaw] Failed to save image to VFS: {e}")
        return None


class FeClawChatService:
    """FeClaw 聊天服务 - ChatService 的 Web 适配层"""

    def __init__(self, db: Session, user_id: int, agent_hash: str = None):
        self.db = db
        self.user_id = user_id
        self._agent_hash = agent_hash

        # Session Memory 提取状态追踪
        self._session_memory_initialized: bool = False
        self._session_memory_last_extract_idx: int = 0
        self._session_memory_tool_calls_since: int = 0

        # User Profile 提取状态追踪
        self._user_profile_initialized: bool = False
        self._user_profile_last_extract_idx: int = 0
        self._user_profile_last_extract_time: float = 0
        self._user_profile_tool_calls_since: int = 0

        # Reflection 事实核查状态追踪
        self._reflection_last_idx: int = 0
        self._reflection_running: bool = False

    @property
    def agent_hash(self) -> str:
        """获取 agent_hash（懒加载）"""
        if self._agent_hash is None:
            from models.database import AgentProfile
            agent = self.db.query(AgentProfile).filter(
                AgentProfile.user_id == self.user_id,
                AgentProfile.status == "initialized"
            ).order_by(AgentProfile.updated_at.desc()).first()
            if agent:
                self._agent_hash = agent.hash
            else:
                raise ValueError(f"No initialized agent found for user {self.user_id}")
        return self._agent_hash
    
    async def chat_stream(
        self,
        user_input: str,
        session_id: Optional[str] = None,
        image_url: Optional[str] = None
    ) -> AsyncGenerator[str, None]:
        """
        流式聊天 - 调用统一的 ChatService
        
        Args:
            user_input: 用户输入
            session_id: 会话 ID（可选）
            image_url: 图片 URL（可选，支持 base64 data URL）
        
        Yields:
            SSE 格式的字符串: "event: token\ndata: {...}\n\n"
        """
        # 获取或创建会话
        session = self.get_or_create_session(session_id)
        
        # 图片处理（与微信端相同的逻辑）
        # 如果有图片，保存到 VFS，然后告诉 Agent 图片路径和快速描述
        actual_user_input = user_input
        if image_url:
            # 下载图片并保存到用户VFS工作区
            vfs_path = await _download_and_save_image_to_vfs(image_url, self.user_id, agent_hash=self.agent_hash)
            if vfs_path:
                # Pre-LLM: 用 Qwen3 VL Flash 快速描述图片
                image_desc = None
                try:
                    from services.image_describer import describe_image_from_path
                    # 构建实际文件系统路径
                    from config import settings
                    import os
                    fs_path = os.path.join(settings.VFS_ROOT, self.agent_hash, vfs_path.lstrip('/'))
                    if not os.path.exists(fs_path):
                        fs_path = os.path.join(settings.VFS_ROOT, f"agents/{self.agent_hash}", vfs_path.lstrip('/'))
                    if os.path.exists(fs_path):
                        image_desc = await describe_image_from_path(fs_path, timeout=15.0)
                except Exception as e:
                    logger.warning(f"[FeClaw] Pre-LLM image description failed: {e}")

                # 构建带描述的提示词
                prefix_parts = [
                    "\n【用户上传图片】",
                    f"图片路径: {vfs_path}",
                    "⚠️ 后续任何工具调用中如需引用此图片，必须使用上述「图片路径」的值，不得使用其他路径或自己构造路径（如 current_image.png 等）。",
                ]
                if image_desc:
                    prefix_parts.append(f"图片概述: {image_desc}")
                    prefix_parts.append("")
                    prefix_parts.append("（以上为预识别描述，供参考。）")
                
                prefix = "\n".join(prefix_parts)
                
                if user_input:
                    actual_user_input = prefix + "\n\n" + user_input
                else:
                    actual_user_input = prefix
                logger.info(f"[FeClaw] Image saved to VFS: {vfs_path}" + (f", described ({len(image_desc)} chars)" if image_desc else ""))
            else:
                # 保存失败，提示用户
                actual_user_input = f"【图片上传失败】\n\n{user_input}" if user_input else "【图片上传失败】"
                logger.warning(f"[FeClaw] Failed to save image to VFS")
        
        # 保存用户消息（如果有图片，记录图片信息）
        if image_url:
            self.add_message(session, "user", f"{user_input} [图片]")
        else:
            self.add_message(session, "user", user_input)
        
        # 调用统一的 ChatService（不传递 image_url，因为已经保存到 VFS）
        chat_service = ChatService(agent_hash=self.agent_hash, user_id=str(self.user_id), channel=CHANNEL_WEB)

        # 从 ConversationSession 加载历史消息并注入 ChatContext（解决会话管理双轨制）
        session_messages = self._parse_messages(session.messages)
        if session_messages:
            chat_service.context.history = [
                {"role": m.get("role", "user"), "content": m.get("content", "")}
                for m in session_messages
            ]
            # 跳过 ChatService 内置的 _load_history，直接使用已注入的历史
            chat_service._history_loaded_from_session = True
        
        full_response = ""
        usage = {"input_tokens": 0, "output_tokens": 0}
        
        # 注意：传递处理后的 user_input（包含图片路径信息）
        async for event in chat_service.chat(actual_user_input):
            if event.type == ChatEventType.TEXT:
                # 真正的流式：直接输出每个 token
                full_response += event.content
                yield f"event: token\ndata: {json.dumps({'content': event.content}, ensure_ascii=False)}\n\n"
            
            elif event.type == ChatEventType.PRE_TOOL:
                # 工具调用前的思考（可选显示）
                yield f"event: thinking\ndata: {json.dumps({'content': event.content}, ensure_ascii=False)}\n\n"
            
            elif event.type == ChatEventType.TOOL_CALL:
                # 工具调用
                self._session_memory_tool_calls_since += 1
                yield f"event: tool\ndata: {json.dumps({'content': event.content, 'tool_name': event.tool_name}, ensure_ascii=False)}\n\n"
                # 工具调用后可能长时间无数据（工具执行中），加填充强制 CDN flush 已输出的内容
                yield f": flush {' ' * 2048}\n\n"
            
            elif event.type == ChatEventType.TOOL_RESULT:
                # 工具结果
                yield f"event: tool_result\ndata: {json.dumps({'content': event.content, 'tool_name': event.tool_name}, ensure_ascii=False)}\n\n"
            
            elif event.type == ChatEventType.DONE:
                usage = {
                    "input_tokens": event.metadata.get("input_tokens", 0),
                    "output_tokens": event.metadata.get("output_tokens", 0)
                }
            
            elif event.type == ChatEventType.KEEPALIVE:
                # 心跳注释（加填充字节强制触发 CDN flush）
                yield ": keepalive " + ("x" * 1024) + "\n\n"
            
            elif event.type == ChatEventType.ERROR:
                yield f"event: error\ndata: {json.dumps({'code': 'LLM_ERROR', 'message': event.error_message}, ensure_ascii=False)}\n\n"
                return
        
        # 保存 AI 回复
        self.add_message(session, "assistant", full_response)

        # 返回完成事件
        yield f"event: done\ndata: {json.dumps({'session_id': session.session_id, 'usage': usage}, ensure_ascii=False)}\n\n"

        # 会话记忆后台提取（非阻塞安全网，ChatService 内部已有主钩子）
        if getattr(settings, 'SESSION_MEMORY_ENABLED', True):
            asyncio.create_task(self._maybe_extract_session_memory(session))

        # 用户画像后台提取（非阻塞）
        if getattr(settings, 'USER_PROFILE_ENABLED', True):
            asyncio.create_task(self._maybe_extract_user_profile(session))

        # 事实核查后台提取（非阻塞）
        if getattr(settings, 'REFLECTION_ENABLED', True):
            asyncio.create_task(self._maybe_trigger_reflection(session, full_response))

    async def _maybe_extract_session_memory(self, session):
        """后置钩子：WeChat/Web 通道的会话记忆提取"""
        try:
            from services.session_memory_service import SessionMemoryService

            svc = SessionMemoryService(agent_hash=self.agent_hash)
            session_messages = self._parse_messages(session.messages)

            # 转换为统一格式
            messages = [
                {"role": m.get("role", "user"), "content": m.get("content", "")}
                for m in session_messages
            ]

            # 检查是否已初始化
            if not self._session_memory_initialized:
                self._session_memory_initialized = svc.is_memory_initialized()

            # 阈值判断
            decision = svc.should_extract(
                messages=messages,
                is_initialized=self._session_memory_initialized,
                last_extract_msg_index=self._session_memory_last_extract_idx,
                tool_calls_since=self._session_memory_tool_calls_since,
            )

            if not decision["should_extract"]:
                logger.debug(
                    "[FeClawChat] Session memory extraction skipped: %s",
                    decision["reason"]
                )
                return

            logger.info(
                "[FeClawChat] Triggering session memory extraction: %s",
                decision["reason"]
            )

            # 执行提取
            success = await svc.extract(messages)

            if success:
                self._session_memory_initialized = True
                self._session_memory_last_extract_idx = len(messages)
                self._session_memory_tool_calls_since = 0
                # 触发蒸馏检查
                await svc.maybe_distill_to_longterm(messages)
                logger.info("[FeClawChat] Session memory extraction completed successfully")
            else:
                self._session_memory_tool_calls_since = 0
                logger.warning("[FeClawChat] Session memory extraction failed")

        except Exception as e:
            self._session_memory_tool_calls_since = 0
            logger.error("[FeClawChat] Session memory extraction error: %s", e, exc_info=True)

    async def _maybe_extract_user_profile(self, session):
        """后置钩子：用户画像提取"""
        try:
            from services.user_profile_service import UserProfileService

            svc = UserProfileService(agent_hash=self.agent_hash)
            session_messages = self._parse_messages(session.messages)

            # 转换为统一格式
            messages = [
                {"role": m.get("role", "user"), "content": m.get("content", "")}
                for m in session_messages
            ]

            # 检查是否已初始化
            if not self._user_profile_initialized:
                self._user_profile_initialized = svc.is_profile_initialized()

            # 阈值判断
            decision = UserProfileService.should_extract(
                messages=messages,
                is_initialized=self._user_profile_initialized,
                last_extract_msg_index=self._user_profile_last_extract_idx,
                last_extract_time=self._user_profile_last_extract_time,
                tool_calls_since=self._user_profile_tool_calls_since,
            )

            if not decision["should_extract"]:
                logger.debug(
                    "[FeClawChat] User profile extraction skipped: %s",
                    decision["reason"]
                )
                return

            logger.info(
                "[FeClawChat] Triggering user profile extraction: %s",
                decision["reason"]
            )

            # 执行提取
            success = await svc.extract(messages)

            if success:
                self._user_profile_initialized = True
                self._user_profile_last_extract_idx = len(messages)
                self._user_profile_last_extract_time = time.time()
                self._user_profile_tool_calls_since = 0
                logger.info("[FeClawChat] User profile extraction completed successfully")
            else:
                self._user_profile_tool_calls_since = 0
                logger.info("[FeClawChat] User profile extraction finished (no changes)")

        except Exception as e:
            self._user_profile_tool_calls_since = 0
            logger.error("[FeClawChat] User profile extraction error: %s", e, exc_info=True)

    async def _maybe_trigger_reflection(self, session, last_assistant_message: str):
        """后置钩子：事实核查触发"""
        try:
            from services.reflection_service import ReflectionService

            svc = ReflectionService(agent_hash=self.agent_hash)
            session_messages = self._parse_messages(session.messages)

            # 转换为统一格式
            messages = [
                {"role": m.get("role", "user"), "content": m.get("content", "")}
                for m in session_messages
            ]

            # 阈值判断
            decision = ReflectionService.trigger_if_needed(
                messages=messages,
                last_reflect_msg_index=self._reflection_last_idx,
                last_assistant_message=last_assistant_message,
                is_running=self._reflection_running,
            )

            if not decision["should_trigger"]:
                logger.debug(
                    "[FeClawChat] Reflection skipped: %s",
                    decision["reason"]
                )
                return

            logger.info(
                "[FeClawChat] Triggering reflection: %s",
                decision["reason"]
            )

            # 标记运行中并执行提取
            self._reflection_running = True
            try:
                success = await svc.extract(messages)

                if success:
                    self._reflection_last_idx = len(messages)
                    logger.info("[FeClawChat] Reflection extraction completed successfully")
                else:
                    logger.info("[FeClawChat] Reflection extraction finished (no report written)")
            finally:
                self._reflection_running = False

        except Exception as e:
            self._reflection_running = False
            logger.error("[FeClawChat] Reflection extraction error: %s", e, exc_info=True)

    def get_or_create_session(
        self,
        session_id: Optional[str] = None
    ) -> ConversationSession:
        """获取或创建会话"""
        if session_id:
            session = self.db.query(ConversationSession).filter(
                ConversationSession.session_id == session_id,
                ConversationSession.user_id == self.user_id
            ).first()
            
            if session:
                return session
        
        # 创建新会话
        import uuid
        new_session_id = session_id or f"sess_{uuid.uuid4().hex[:16]}"
        
        session = ConversationSession(
            session_id=new_session_id,
            user_id=self.user_id,
            messages="[]",
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            message_count=0
        )
        
        # 渠道信息存储在 topic 字段
        session.topic = f"[{CHANNEL_WEB}]"
        
        self.db.add(session)
        self.db.commit()
        self.db.refresh(session)
        
        return session
    
    def _parse_messages(self, messages_json: str) -> list:
        """安全解析消息 JSON"""
        try:
            return json.loads(messages_json)
        except json.JSONDecodeError:
            logger.warning(f"[FeClaw] Failed to parse messages JSON")
            return []

    def get_session_list(self, limit: int = 20) -> list:
        """获取会话列表"""
        sessions = self.db.query(ConversationSession).filter(
            ConversationSession.user_id == self.user_id,
            ConversationSession.is_archived == False
        ).filter(
            ConversationSession.topic.like(f"[{CHANNEL_WEB}]%")
        ).order_by(
            ConversationSession.updated_at.desc()
        ).limit(limit).all()

        result = []
        for session in sessions:
            messages = self._parse_messages(session.messages)
            first_user_msg = ""
            for msg in messages:
                if msg.get("role") == "user":
                    first_user_msg = msg.get("content", "")[:50]
                    break
            
            result.append({
                "session_id": session.session_id,
                "message_count": session.message_count,
                "created_at": session.created_at.strftime("%Y-%m-%d %H:%M") if session.created_at else "",
                "updated_at": session.updated_at.strftime("%Y-%m-%d %H:%M") if session.updated_at else "",
                "first_message": first_user_msg
            })
        
        return result
    
    def get_session(self, session_id: str) -> Optional[dict]:
        """获取会话详情"""
        session = self.db.query(ConversationSession).filter(
            ConversationSession.session_id == session_id,
            ConversationSession.user_id == self.user_id
        ).first()
        
        if not session:
            return None

        messages = self._parse_messages(session.messages)

        return {
            "session_id": session.session_id,
            "messages": messages,
            "message_count": session.message_count,
            "created_at": session.created_at.strftime("%Y-%m-%d %H:%M") if session.created_at else "",
            "updated_at": session.updated_at.strftime("%Y-%m-%d %H:%M") if session.updated_at else ""
        }
    
    def archive_session(self, session_id: str) -> bool:
        """归档会话"""
        session = self.db.query(ConversationSession).filter(
            ConversationSession.session_id == session_id,
            ConversationSession.user_id == self.user_id
        ).first()
        
        if not session:
            return False
        
        session.is_archived = True
        self.db.commit()
        return True
    
    def add_message(self, session: ConversationSession, role: str, content: str) -> None:
        """添加消息到会话"""
        messages = self._parse_messages(session.messages)
        messages.append({
            "role": role,
            "content": content,
            "timestamp": datetime.utcnow().isoformat()
        })
        session.messages = json.dumps(messages, ensure_ascii=False)
        session.message_count = len(messages)
        session.updated_at = datetime.utcnow()
        self.db.commit()
