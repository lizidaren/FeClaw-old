"""
聊天业务服务 - 渠道无关的 AI 对话核心逻辑

职责：
- 构建系统提示词（从 VFS 读取 soul/identity/user/memory）
- 管理 AI 对话流程（流式响应、工具调用）
- 处理消息压缩和历史管理
- 会话管理（创建/恢复/保存）

使用方式：
    chat = ChatService(user_id="2", channel="wechat")
    async for event in chat.chat("你好"):
        if event.type == ChatEventType.TEXT:
            print(event.content)
        elif event.type == ChatEventType.DONE:
            print("对话结束")
"""

import logging
from typing import AsyncGenerator, Optional, List, Dict, Any
from datetime import datetime

from models.chat import ChatEvent, ChatEventType, ChatContext
from services.virtual_filesystem import VirtualFileSystem
from services.agent_service import AgentService
from services.llm_service import llm_service
from models.database import get_db, ConversationSession

logger = logging.getLogger(__name__)

# 最大历史消息对数
MAX_HISTORY_MESSAGES = 20


class ChatService:
    """聊天业务服务 - 渠道无关"""
    
    def __init__(self, user_id: str, channel: str = "api"):
        """
        初始化聊天服务
        
        Args:
            user_id: 用户 ID
            channel: 渠道标识（wechat, api, web 等）
        """
        self.user_id = str(user_id)
        self.channel = channel
        self.vfs = VirtualFileSystem(self.user_id)
        self.agent = AgentService(self.user_id)
        self.context = ChatContext(user_id=self.user_id, channel=channel)
    
    async def chat(
        self, 
        user_input: str, 
        image_url: Optional[str] = None,
        skip_history: bool = False
    ) -> AsyncGenerator[ChatEvent, None]:
        """
        核心 AI 对话方法
        
        Args:
            user_input: 用户输入
            image_url: 图片 URL（可选）
            skip_history: 是否跳过历史加载
        
        Yields:
            ChatEvent: 对话事件流
        """
        try:
            # 1. 构建系统提示词
            system_prompt = self.build_system_prompt()
            
            # 2. 加载历史消息
            if not skip_history:
                await self._load_history()
                yield ChatEvent(
                    type=ChatEventType.HISTORY_LOADED,
                    metadata={"count": len(self.context.history)}
                )
            
            # 3. 构建消息列表
            messages = self._build_messages(system_prompt, user_input, image_url)
            
            # 4. 调用 AI 进行对话
            full_response = ""
            current_tool_call = None
            
            async for event in self._stream_ai_response(messages):
                if event.type == ChatEventType.TEXT:
                    full_response += event.content
                yield event
            
            # 5. 保存对话历史
            self._save_conversation(user_input, full_response)
            
            # 6. 发送完成事件
            yield ChatEvent(
                type=ChatEventType.DONE,
                content=full_response,
                metadata={"channel": self.channel}
            )
            
        except Exception as e:
            logger.error(f"[ChatService] chat error: {e}", exc_info=True)
            yield ChatEvent(
                type=ChatEventType.ERROR,
                error_message=str(e)
            )
    
    def build_system_prompt(self) -> str:
        """从 VFS 读取配置，构建系统提示词"""
        parts = []
        
        # 1. 读取人格设定
        soul_content = self._read_vfs_file('/workspace/agent/soul.md')
        if soul_content:
            parts.append(f"【人格设定】\n{soul_content}")
        
        # 2. 读取身份配置
        identity_content = self._read_vfs_file('/workspace/agent/identity.md')
        if identity_content:
            parts.append(f"【身份配置】\n{identity_content}")
        
        # 3. 读取用户信息
        user_content = self._read_vfs_file('/workspace/agent/user.md')
        if user_content:
            parts.append(f"【用户信息】\n{user_content}")
        
        # 4. 读取长期记忆
        memory_content = self._read_vfs_file('/workspace/agent/memory.md')
        if memory_content:
            parts.append(f"【长期记忆】\n{memory_content}")
        
        # 5. 平台信息
        platform_info = self._read_vfs_file('/public/feclaw/index.md')
        if platform_info:
            parts.append(f"【平台信息】\n{platform_info}")
        
        # 6. 工具调用原则
        parts.append("""【重要：工具调用原则】
- 当需要获取信息或执行操作时，必须真正调用工具，不要编造或复用历史结果。
- 历史消息中带有 [⚠️ 历史工具调用结果/历史错误信息] 标记的内容可能已过时，请重新调用工具确认当前状态。
- 即使历史中某个工具曾报错，也请再次尝试调用，因为问题可能已修复。""")
        
        return "\n\n".join(parts)
    
    def _read_vfs_file(self, path: str) -> Optional[str]:
        """从 VFS 读取文件内容"""
        try:
            content = self.vfs.cat(path)
            if content and not content.startswith('Error'):
                return content.strip()
        except Exception as e:
            logger.debug(f"[ChatService] VFS read error for {path}: {e}")
        return None
    
    async def _load_history(self):
        """加载对话历史"""
        # TODO: 从数据库加载历史消息
        pass
    
    def _build_messages(
        self, 
        system_prompt: str, 
        user_input: str,
        image_url: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """构建消息列表"""
        messages = [{"role": "system", "content": system_prompt}]
        
        # 添加历史消息
        messages.extend(self.context.history)
        
        # 添加用户消息
        if image_url:
            # 多模态消息
            messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": user_input},
                    {"type": "image_url", "image_url": {"url": image_url}}
                ]
            })
        else:
            messages.append({"role": "user", "content": user_input})
        
        return messages
    
    async def _stream_ai_response(
        self, 
        messages: List[Dict[str, Any]]
    ) -> AsyncGenerator[ChatEvent, None]:
        """流式调用 AI 并处理工具调用"""
        try:
            # 使用 AgentService 进行对话（支持工具调用）
            response_text = ""
            async for step in self.agent.chat_with_tools(messages=messages):
                if step.step_type == "token":
                    # 流式输出文本片段（真正的流式）
                    response_text += step.content
                    yield ChatEvent(
                        type=ChatEventType.TEXT,
                        content=step.content
                    )
                elif step.step_type == "pre_tool":
                    # 工具调用前的思考
                    yield ChatEvent(
                        type=ChatEventType.PRE_TOOL,
                        content=step.content or ""
                    )
                elif step.step_type == "tool_call":
                    # 工具调用
                    yield ChatEvent(
                        type=ChatEventType.TOOL_CALL,
                        tool_name=step.tool_name,
                        tool_args=step.tool_args,
                        content=step.content or ""
                    )
                elif step.step_type == "tool_result":
                    # 工具执行结果
                    yield ChatEvent(
                        type=ChatEventType.TOOL_RESULT,
                        tool_name=step.tool_name,
                        tool_result=step.tool_result,
                        content=step.content or ""
                    )
                elif step.step_type == "final":
                    # 最终响应（可能是工具超限时的提示）
                    if step.content and step.content.strip():
                        response_text += step.content
                        yield ChatEvent(
                            type=ChatEventType.TEXT,
                            content=step.content
                        )
            
            # 流式输出完成后，发送 DONE 事件
            yield ChatEvent(
                type=ChatEventType.DONE,
                metadata={"input_tokens": 0, "output_tokens": 0}
            )
                    
        except Exception as e:
            logger.error(f"[ChatService] AI response error: {e}", exc_info=True)
            yield ChatEvent(
                type=ChatEventType.ERROR,
                error_message=str(e)
            )
    
    def _save_conversation(self, user_input: str, response: str):
        """保存对话记录"""
        self.context.history.append({"role": "user", "content": user_input})
        self.context.history.append({"role": "assistant", "content": response})
        
        # 限制历史长度
        if len(self.context.history) > MAX_HISTORY_MESSAGES * 2:
            self.context.history = self.context.history[-MAX_HISTORY_MESSAGES * 2:]
    
    @staticmethod
    def compact_messages(messages: List[Dict], max_pairs: int = MAX_HISTORY_MESSAGES) -> List[Dict]:
        """
        压缩消息历史
        
        Args:
            messages: 消息列表
            max_pairs: 最大消息对数
        
        Returns:
            压缩后的消息列表
        """
        if len(messages) <= max_pairs * 2:
            return messages
        
        # 保留系统消息
        system_messages = [m for m in messages if m.get("role") == "system"]
        other_messages = [m for m in messages if m.get("role") != "system"]
        
        # 保留最近的消息对
        kept_messages = other_messages[-max_pairs * 2:]
        
        # 生成摘要（可选）
        # summary = ChatService._summarize_messages(other_messages[:-max_pairs * 2])
        
        return system_messages + kept_messages
    
    @staticmethod
    def _summarize_messages(messages: List[Dict]) -> str:
        """生成消息摘要"""
        if not messages:
            return ""
        
        # 简单摘要：提取关键信息
        summary_parts = []
        for msg in messages:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")[:100]
            summary_parts.append(f"{role}: {content}...")
        
        return "\n".join(summary_parts)
