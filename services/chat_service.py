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
from contextlib import contextmanager

from models.chat import ChatEvent, ChatEventType, ChatContext
from services.virtual_filesystem import VirtualFileSystem
from services.agent_service import AgentService
from services.point_service import PointService
from services.message_compactor import estimate_tokens
from models.database import SessionLocal, AgentProfile, ChatHistory

logger = logging.getLogger(__name__)


@contextmanager
def get_session():
    """SessionLocal 的上下文管理器"""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()

# Agent 初始化提示模板
AGENT_PENDING_PROMPT = """Agent 尚未初始化

此 Agent 正处于待初始化状态，需要完成初始化后才能正常使用。

请通过管理控制台完成 Agent 初始化配置。

初始化完成后，Agent 将能够：
- 读取人格设定（soul.md）
- 配置身份信息（identity.md）
- 存储用户偏好（user.md）
- 管理长期记忆（memory.md）

如果您是管理员，请尽快完成初始化配置。
"""

# 最大历史消息对数
MAX_HISTORY_MESSAGES = 20


class ChatService:
    """聊天业务服务 - 渠道无关"""

    def __init__(self, agent_hash: str = None, user_id: str = None, channel: str = "api"):
        """
        初始化聊天服务

        Args:
            agent_hash: Agent hash（推荐，用于 Agent 隔离）
            user_id: 用户 ID（向后兼容，如果没有 agent_hash 则从用户获取活跃 Agent）
            channel: 渠道标识（wechat, api, web 等）
        """
        self.channel = channel
        self._agent_status = None  # 缓存 Agent 状态

        # 确定 agent_hash
        if agent_hash:
            self.agent_hash = agent_hash
            self._user_id = None  # 懒加载
        elif user_id:
            # 向后兼容：从用户获取活跃 Agent
            with get_session() as db:
                agent = db.query(AgentProfile).filter(
                    AgentProfile.user_id == int(user_id),
                    AgentProfile.status == "initialized"
                ).order_by(AgentProfile.updated_at.desc()).first()
                if agent:
                    self.agent_hash = agent.hash
                    self._user_id = str(user_id)
                    self._agent_status = agent.status
                else:
                    raise ValueError(f"No initialized agent found for user {user_id}")
        else:
            raise ValueError("Either agent_hash or user_id must be provided")

        # 使用 agent_hash 初始化 VFS 和 Agent
        self.vfs = VirtualFileSystem(agent_hash=self.agent_hash)
        self.agent = AgentService(self.agent_hash)
        self.context = ChatContext(user_id=self.user_id, channel=channel)
        self._history_loaded_from_session = False  # 由 FeClawChatService 设置

    def _check_agent_status(self) -> str:
        """检查 Agent 状态（懒加载）"""
        if self._agent_status is None:
            with get_session() as db:
                agent = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
                if agent:
                    self._agent_status = agent.status
                else:
                    self._agent_status = "unknown"
        return self._agent_status

    @property
    def user_id(self) -> str:
        """获取所属用户 ID（懒加载）"""
        if self._user_id is None:
            with get_session() as db:
                agent = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
                if agent:
                    self._user_id = str(agent.user_id)
                else:
                    raise ValueError(f"Agent {self.agent_hash} not found")
        return self._user_id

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
            # 1. 检查 Agent 状态
            agent_status = self._check_agent_status()
            if agent_status == "pending":
                # Agent 未初始化，返回提示信息
                yield ChatEvent(
                    type=ChatEventType.TEXT,
                    content=AGENT_PENDING_PROMPT
                )
                yield ChatEvent(
                    type=ChatEventType.DONE,
                    content=AGENT_PENDING_PROMPT,
                    metadata={"channel": self.channel, "agent_status": "pending"}
                )
                return

            # 2. 检查每日配额（原子操作：检查 + 扣减）
            if not PointService.try_deduct(self.user_id):
                yield ChatEvent(
                    type=ChatEventType.ERROR,
                    error_message="今日对话次数已达上限"
                )
                return

            # 3. 构建系统提示词
            system_prompt = self.build_system_prompt()

            # 4. 加载历史消息
            if not skip_history and not self._history_loaded_from_session:
                await self._load_history()
                yield ChatEvent(
                    type=ChatEventType.HISTORY_LOADED,
                    metadata={"count": len(self.context.history)}
                )

            # 5. 构建消息列表
            messages = self._build_messages(system_prompt, user_input, image_url)

            # 6. 调用 AI 进行对话
            full_response = ""
            current_tool_call = None

            async for event in self._stream_ai_response(messages):
                if event.type == ChatEventType.TEXT:
                    full_response += event.content
                yield event

            # 7. 保存对话历史
            self._save_conversation(user_input, full_response)

            # 9. 发送完成事件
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
        """构建系统提示词，优先使用 AgentProfile.system_prompt，否则从 VFS 读取"""

        # 1. 优先检查 AgentProfile 中的自定义 system_prompt
        with get_session() as db:
            profile = db.query(AgentProfile).filter(
                AgentProfile.hash == self.agent_hash
            ).first()
            if profile and profile.system_prompt:
                return profile.system_prompt

        # 2. 回退到 VFS 读取
        parts = []

        # 读取人格设定
        soul_content = self._read_vfs_file('/workspace/agent/soul.md')
        if soul_content:
            parts.append(f"【人格设定】\n{soul_content}")

        # 读取身份配置
        identity_content = self._read_vfs_file('/workspace/agent/identity.md')
        if identity_content:
            parts.append(f"【身份配置】\n{identity_content}")

        # 读取用户信息
        user_content = self._read_vfs_file('/workspace/agent/user.md')
        if user_content:
            parts.append(f"【用户信息】\n{user_content}")

        # 读取长期记忆
        memory_content = self._read_vfs_file('/workspace/agent/memory.md')
        if memory_content:
            parts.append(f"【长期记忆】\n{memory_content}")

        # 平台信息
        platform_info = self._read_vfs_file('/public/feclaw/index.md')
        if platform_info:
            parts.append(f"【平台信息】\n{platform_info}")

        # 工具调用原则（从公共空间读取）
        principles_content = self._read_vfs_file('/public/feclaw/principles.md')
        if principles_content:
            parts.append(f"【重要：工具调用原则】\n{principles_content}")
        else:
            parts.append("""【重要：工具调用原则】
- 当需要获取信息或执行操作时，必须真正调用工具，不要编造或复用历史结果。
- 工具返回的结果是**实时准确信息**，你的训练数据可能已过时或不准确。**必须基于工具返回的结果回答**，不要使用自己的知识覆盖工具结果。
- 历史消息中带有 [⚠️ 历史工具调用结果/历史错误信息] 标记的内容可能已过时，请重新调用工具确认当前状态。
- 即使历史中某个工具曾报错，也请再次尝试调用，因为问题可能已修复。""")

        # 会话管理提示
        session_mgmt = self._read_vfs_file('/public/feclaw/session_management.md')
        if session_mgmt:
            parts.append(f"【会话管理】\n{session_mgmt}")
        else:
            parts.append("""【会话管理】
你可以使用以下工具管理对话会话：
- end_conversation: 结束当前对话并保存会话记录
- list_conversations: 列出用户的所有已保存会话
- load_conversation: 加载指定的历史会话继续对话
- search_sessions: 根据关键词搜索相关会话
- auto_suggest_session: 根据当前对话内容自动建议相关历史会话
当用户想要回顾之前的讨论或切换到其他话题时，主动使用这些工具帮助管理会话。""")

        # 图片处理提示
        image_processing = self._read_vfs_file('/public/feclaw/image_processing.md')
        if image_processing:
            parts.append(f"【图片处理】\n{image_processing}")
        else:
            parts.append("""【图片处理】
当用户发送图片时：
1. 图片会保存到 VFS 工作区路径下（"图片路径"）。
2. 系统已用 4 维度并行预识别对图片进行分析，提供"图片概述"作为参考（含场景/文字/风格/意图）。
3. 收到图片后，先检查图片与对话上下文的关联性：
   - **若用户没有附上文字说明**：即使意图分析显示是转换话题，**也不要对图片做深度分析**。只需回复"收到图片，等待您继续输入"即可。用户可能只是想分享、或者正在编辑文字消息（微信中图片先于文字到达很常见）。
   - **若用户附带了文字**：先检查图片是否与上下文相关，再根据用户指示处理。

4. 后续处理原则：
   - **如果用户没有附上文字说明，或任务没有被确认非常难 → 不要用重量级模型**。
   - 使用 spawn_subagent 跑**轻量模型**（如 `qwen3.6-35b-a3b`、`qwen3-vl-flash`）完成 OCR/文字提取是完全可接受的。
   - 仅当轻量模型结果不理想时，才考虑切换到重量级模型（如 `doubao-seed-2-0-pro-260215`）。
   - 如果用户只是发图没有说任何话，表示收到即可，等用户说明意图。
   - 如果用户明确要求分析图片内容，可用 spawn_subagent + 轻量模型。

【模型选择参考】
spawn_subagent 的 model 参数选择：
  - 优先使用 **轻量模型**：`qwen3.6-35b-a3b`（最快，MoE 3B激活，首token约1s）或 `qwen3-vl-flash`
  - `doubao-seed-2-0-pro-260215` **如非必要绝对不要使用**，该系列模型速度远慢于 Qwen/DeepSeek（数秒级 vs 1秒级）。**默认永远先用 qwen3.6-35b-a3b 或 qwen3-vl-flash**，确认结果不行再考虑升级。
  - 策略：先用 Qwen 快速跑一次，结果不理想再切重量级模型
  - reasoning_effort 一般用 "off"，仅极复杂推理时用 "high"
  - `auto` 自动选择轻量模型（推荐）""")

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
        """从 ChatHistory 表加载对话历史，注入到 ChatContext"""
        try:
            with get_session() as db:
                records = db.query(ChatHistory).filter(
                    ChatHistory.user_id == int(self.user_id),
                    ChatHistory.agent_hash == self.agent_hash
                ).order_by(ChatHistory.created_at.asc()).limit(
                    MAX_HISTORY_MESSAGES * 2
                ).all()
                self.context.history = [
                    {"role": r.role, "content": r.content}
                    for r in records
                ]
        except Exception as e:
            logger.debug(f"[ChatService] Failed to load history: {e}")
    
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
                elif step.step_type == "keepalive":
                    # 工具执行心跳，透传给前端
                    yield ChatEvent(
                        type=ChatEventType.KEEPALIVE,
                        content=step.content or ""
                    )

            # 注意：DONE 事件由 chat() 方法统一发送，避免重复

        except Exception as e:
            logger.error(f"[ChatService] AI response error: {e}", exc_info=True)
            yield ChatEvent(
                type=ChatEventType.ERROR,
                error_message=str(e)
            )
    
    def _save_conversation(self, user_input: str, response: str):
        """保存对话记录到内存和数据库"""

        # 保存到内存
        self.context.history.append({"role": "user", "content": user_input})
        self.context.history.append({"role": "assistant", "content": response})

        # 限制历史长度
        if len(self.context.history) > MAX_HISTORY_MESSAGES * 2:
            self.context.history = self.context.history[-MAX_HISTORY_MESSAGES * 2:]

        # 自动触发消息压缩（token估算超过阈值时）
        total_est = sum(
            estimate_tokens(msg.get("content", ""))
            for msg in self.context.history
        )

        if total_est > 80000:
            from services.message_compactor import MessageCompactor
            compactor = MessageCompactor(max_tokens=80000)
            self.context.history = compactor.l2_shear(self.context.history)
            self.context.history = compactor.l3_micro_compact(self.context.history)
            total_est = sum(
                len(msg.get("content", "")) / 2
                for msg in self.context.history
            )
            if total_est > 80000:
                self.context.history = compactor.l4_context_crash(self.context.history)

        # 保存到数据库（ChatHistory 表）
        try:
            with get_session() as db:
                # 保存用户消息
                user_msg = ChatHistory(
                    user_id=int(self.user_id),
                    agent_hash=self.agent_hash,
                    role="user",
                    content=user_input,
                    created_at=datetime.utcnow()
                )
                db.add(user_msg)

                # 保存助手响应
                assistant_msg = ChatHistory(
                    user_id=int(self.user_id),
                    agent_hash=self.agent_hash,
                    role="assistant",
                    content=response,
                    created_at=datetime.utcnow()
                )
                db.add(assistant_msg)

                db.commit()
                logger.debug(f"[ChatService] Saved conversation to database: user_id={self.user_id}, agent_hash={self.agent_hash}")
        except Exception as e:
            logger.warning(f"[ChatService] Failed to save conversation to database: {e}")
