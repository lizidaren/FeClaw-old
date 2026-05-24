"""
Agent 核心服务
处理对话、上下文管理、工具调用
"""

import json
import logging
import asyncio
import threading
from datetime import datetime
from typing import List, Dict, Optional, AsyncGenerator

from config import settings
from models.database import SessionLocal, AgentProfile
from services.llm_service import llm_service
from services.agent_tools_service import AgentToolsService, Step
from services.workspace_service import get_agent_workspace_root
from services.message_compactor import MessageCompactor

logger = logging.getLogger(__name__)

# 110K tokens 触发压缩（简单实现）
CONTEXT_LIMIT = 110000


class AgentService:
    _memory_lock = threading.Lock()

    def __init__(self, agent_hash: str):
        """
        初始化 Agent 服务

        Args:
            agent_hash: Agent 的 4 位 hash
        """
        self.agent_hash = agent_hash
        self._user_id = None
        self._agent_profile = None
        self.tools = AgentToolsService(agent_hash)
        self.workspace_root = get_agent_workspace_root(agent_hash)
        self._skip_compact = False  # 防止 pre_compact 递归调用 compact
    
    @property
    def user_id(self) -> str:
        """获取所属用户 ID（懒加载）"""
        if self._user_id is None:
            db = SessionLocal()
            try:
                agent = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
                if agent:
                    self._user_id = str(agent.user_id)
                    self._agent_profile = agent
                else:
                    raise ValueError(f"Agent {self.agent_hash} not found")
            finally:
                db.close()
        return self._user_id
    
    @property
    def agent_profile(self) -> AgentProfile:
        """获取 AgentProfile（懒加载）"""
        if self._agent_profile is None:
            db = SessionLocal()
            try:
                self._agent_profile = db.query(AgentProfile).filter(AgentProfile.hash == self.agent_hash).first()
                if not self._agent_profile:
                    raise ValueError(f"Agent {self.agent_hash} not found")
            finally:
                db.close()
        return self._agent_profile

    async def chat(self, messages: List[Dict], stream: bool = True) -> AsyncGenerator[str, None]:
        """对话入口，自动管理上下文和工具调用"""
        # 1. 检查是否需要压缩（跳过内部调用，防止递归）
        total_tokens = self._estimate_tokens(messages)
        if total_tokens > CONTEXT_LIMIT and not self._skip_compact:
            messages = await self._compact_context(messages)

        # 2. 调用 LLM（带工具）
        tool_definitions = self._get_tool_definitions()

        full_response = ""
        async for chunk in llm_service.chat(
            messages=messages,
            provider=settings.AGENT_LLM_PROVIDER,
            model=settings.AGENT_LLM_MODEL,
            stream=stream,
            request_type="agent_chat"
        ):
            # 检查是否需要工具调用（简化实现：非流式处理）
            full_response += chunk

        # 检查是否有工具调用（DeepSeek 格式）
        # 这里简化处理，如果响应中包含工具调用标记，则执行工具
        # 实际实现需要根据 LLM 返回的 tool_calls 处理

        yield full_response

    async def chat_with_tools(self, messages: List[Dict]) -> AsyncGenerator[Step, None]:
        """带工具调用的对话（流式），使用 DeepSeek function calling，逐token yield"""
        MAX_TOOL_ROUNDS = 50

        # 0. 检查 Agent 状态
        if self.agent_profile.status == "pending":
            yield Step(step_type="error", content=f"Agent #{self.agent_hash} 尚未初始化，请先通过控制台初始化")
            return
        if self.agent_profile.status == "suspended":
            yield Step(step_type="error", content=f"Agent #{self.agent_hash} 已被暂停")
            return

        # 1. 检查是否需要压缩（跳过内部调用，防止递归）
        total_tokens = self._estimate_tokens(messages)
        if total_tokens > CONTEXT_LIMIT and not self._skip_compact:
            messages = await self._compact_context(messages)

        # 复制消息列表，避免修改原始消息
        working_messages = messages.copy()
        tool_definitions = self._get_tool_definitions()

        for round_num in range(MAX_TOOL_ROUNDS):
            # 如果是第二轮及以后（即工具执行后），先输出分隔空行
            if round_num > 0:
                yield Step(step_type="token", content="\n\n")
            
            # 使用流式调用 LLM
            tool_calls = None
            full_content = ""
            
            try:
                async for event in llm_service.chat_with_tools_stream(
                    messages=working_messages,
                    provider=settings.AGENT_LLM_PROVIDER,
                    model=settings.AGENT_LLM_MODEL,
                    tools=tool_definitions,
                    reasoning_effort=settings.AGENT_LLM_REASONING_EFFORT,
                ):
                    if event["type"] == "token":
                        # 流式输出文本片段
                        full_content += event["content"]
                        yield Step(step_type="token", content=event["content"])

                    elif event["type"] == "done":
                        # 流结束，获取完整信息
                        tool_calls = event.get("tool_calls")
                        full_content = event.get("content", full_content)
            except Exception as e:
                logger.error(f"[AgentService] LLM API 调用失败: {e}", exc_info=True)
                yield Step(step_type="error", content=f"LLM API 调用失败: {e}")
                return

            if not tool_calls:
                # 没有工具调用，流式输出已完成，返回
                return

            # 有工具调用，执行工具
            # 先添加 assistant 消息（带 tool_calls 和 reasoning_content）
            assistant_msg = {
                "role": "assistant",
                "content": full_content if full_content else None,
                "tool_calls": tool_calls
            }
            # DeepSeek 要求：如果 response 包含 reasoning_content，后续请求必须传回
            reasoning_content = event.get("reasoning_content", "")
            if reasoning_content:
                assistant_msg["reasoning_content"] = reasoning_content
            working_messages.append(assistant_msg)

            # 发送工具调用步骤（简洁提示）
            if tool_calls:
                func_names = [tc["function"]["name"] for tc in tool_calls]
                yield Step(
                    step_type="tool_call",
                    content=f"🔧 执行工具: {', '.join(func_names)}",
                    tool_name=func_names[0] if len(func_names) == 1 else None,
                    tool_args={}
                )

            # 执行每个工具调用，添加工具结果
            for tc in tool_calls:
                func_name = tc["function"]["name"]
                args_str = tc["function"]["arguments"]
                try:
                    args = json.loads(args_str)
                except json.JSONDecodeError as e:
                    error_msg = f"Error: tool_calls 参数 JSON 解析失败: {e}。原始参数: {args_str[:500]}"
                    logger.error(f"[AgentService] {error_msg}")
                    working_messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": func_name,
                        "content": error_msg
                    })
                    continue

                # 执行工具（带超时控制 + 心跳保活）
                tool_task = asyncio.create_task(self.execute_tool(func_name, args))
                tool_result = None
                try:
                    while True:
                        done, _ = await asyncio.wait([tool_task], timeout=5.0)
                        if tool_task in done:
                            tool_result = tool_task.result()
                            break
                        # 每 5 秒发送心跳，避免 CDN/代理空闲超时断开
                        yield Step(step_type="keepalive", content="⏳ 工具执行中...")
                    await asyncio.wait_for(asyncio.sleep(0), timeout=0.1)  # 防止取消任务残留
                except asyncio.TimeoutError:
                    tool_result = f"Error: 工具 {func_name} 执行超时"
                except Exception as e:
                    tool_result = f"Error: 工具 {func_name} 执行失败: {e}"
                finally:
                    if not tool_task.done():
                        tool_task.cancel()

                # 发送工具结果步骤（简洁提示）
                result_preview = tool_result[:200] + "..." if len(tool_result) > 200 else tool_result
                yield Step(
                    step_type="tool_result",
                    content=f"✅ 完成: {result_preview}",
                    tool_name=func_name,
                    tool_result=tool_result
                )

                # 将工具结果添加为消息
                enhanced_result = tool_result
                if func_name == "web_search":
                    enhanced_result = "⚠️ 这是搜索引擎返回的实时搜索结果，不是模型训练数据。你必须严格基于以下搜索结果回答用户的问题，不得编造、不得忽略、不得替换为你的训练记忆：\n\n" + tool_result
                working_messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": func_name,
                    "content": enhanced_result
                })

        # 超过最大轮次，返回提示
        yield Step(step_type="final", content="抱歉，工具调用次数过多，请简化请求。")

    def _estimate_tokens(self, messages: List[Dict]) -> int:
        from services.llm_service import llm_service
        return llm_service.estimate_tokens(messages)

    async def _compact_context(self, messages: List[Dict]) -> List[Dict]:
        """压缩上下文：使用 MessageCompactor 保留最近 N 轮 + 历史摘要

        流程：
        1. 调用 pre_compact 要求 Agent 保存重要信息到工作目录
        2. 对历史消息分组并生成 LLM 摘要
        3. 组装结果
        """
        if not messages:
            return messages

        compactor = MessageCompactor(max_recent=20, compression_ratio=0.3)
        # 传入 self 作为 agent 参数，使 MessageCompactor 能够：
        # 1. 在压缩前发送内部消息要求保存记忆
        # 2. 调用 chat_with_tools 获取 Agent 响应
        # 现在 compact() 是异步方法，可以直接 await
        compressed = await compactor.compact(messages, agent=self)

        # 写入 memory.md
        original_count = len(messages)
        summary = f"\n## {datetime.now().strftime('%Y-%m-%d')} 上下文压缩\n- 原始消息数: {original_count}\n- 压缩后: {len(compressed)} 条\n"
        self._append_to_memory(summary)

        return compressed

    def _append_to_memory(self, content: str):
        """追加内容到 memory.md（通过 VFS，线程安全）"""
        with self._memory_lock:
            # 通过 VFS 写入，确保 ChatService 的 system prompt 能读到记忆
            try:
                self.tools.vfs.echo(content, '/workspace/agent/memory.md', append=True)
            except Exception as e:
                logger.error(f"[AgentService] VFS 记忆追加失败: {e}")

    def _get_tool_definitions(self) -> List[Dict]:
        """返回工具定义列表（从 TOOL_REGISTRY 自动生成）"""
        from services.tool_registry import get_tool_schemas
        return get_tool_schemas()

    async def execute_tool(self, tool_name: str, arguments: Dict) -> str:
        """执行工具调用（异步）"""
        from services.tool_registry import get_tool

        # list_subagent_roles 特殊处理（无参数工具，直接调用）
        if tool_name == "list_subagent_roles":
            result = self.tools.list_subagent_roles()
            result_str = result if isinstance(result, str) else json.dumps(result)
            return self.tools._truncate_tool_result(
                result=result_str,
                tool_name=tool_name,
                tool_args={}
            )

        tool_entry = get_tool(tool_name)
        if not tool_entry:
            return f"Error: 未知工具 {tool_name}"

        method = getattr(self.tools, tool_name, None)
        if not method:
            return f"Error: 工具 {tool_name} 在 AgentToolsService 上不可用"

        try:
            # 过滤参数：只传 tool_entry 中声明的参数
            valid_args = {}
            import inspect
            for key in tool_entry["param_names"]:
                if key in arguments:
                    valid_args[key] = arguments[key]

            # 异步工具直接 await，同步工具在线程池执行（避免阻塞事件循环）
            loop = asyncio.get_event_loop()
            if inspect.iscoroutinefunction(method):
                result = await method(**valid_args)
            else:
                result = await loop.run_in_executor(None, lambda: method(**valid_args))

            # 处理返回的 coroutine（如 spawn_subagent 的 ThreadPoolExecutor 封装）
            if inspect.iscoroutine(result):
                result = await result

            result_str = result if isinstance(result, str) else json.dumps(result)

            # P0-Tool-Result-Budget: 截断超大工具结果
            result_str = self.tools._truncate_tool_result(
                result=result_str,
                tool_name=tool_name,
                tool_args=valid_args
            )

            return result_str
        except Exception as e:
            return f"Error: {e}"

    async def _parse_and_execute_tools(self, response: str) -> Optional[str]:
        """解析响应中的工具调用并执行"""
        import re
        from services.tool_registry import get_all_tool_names

        # 简化的工具调用解析：匹配 `tool_name(arg1="value1", arg2="value2")` 格式
        pattern = r'(\w+)\(([^)]*)\)'
        matches = re.findall(pattern, response)

        allowed_tools = get_all_tool_names()

        results = []
        for tool_name, args_str in matches:
            if tool_name not in allowed_tools:
                continue

            # 解析参数
            args = {}
            arg_pattern = r'(\w+)=(["\'])(.*?)\2'
            for match in re.finditer(arg_pattern, args_str):
                args[match.group(1)] = match.group(3)

            if args:
                result = await self.execute_tool(tool_name, args)
                results.append(f"[{tool_name}] {result}")

        return "\n".join(results) if results else None
