"""
Agent 核心服务
处理对话、上下文管理、工具调用 — 委托 AgentExecutor 执行
"""

import json
import logging
from typing import List, Dict, Optional, AsyncGenerator

from config import settings
from services.llm_service import llm_service
from services.agent_tools_service import AgentToolsService, Step
from services.agent_executor import AgentExecutor, CONTEXT_LIMIT
from services.workspace_service import get_agent_workspace_root

logger = logging.getLogger(__name__)


class AgentService:
    """Agent 服务：调度层，持有 AgentExecutor 并委托执行逻辑"""

    def __init__(self, agent_hash: str):
        """
        初始化 Agent 服务

        Args:
            agent_hash: Agent 的 4 位 hash
        """
        self.agent_hash = agent_hash
        self.tools = AgentToolsService(agent_hash)
        self.executor = AgentExecutor(agent_hash, self.tools)
        self.workspace_root = get_agent_workspace_root(agent_hash)

    @property
    def user_id(self) -> str:
        """获取所属用户 ID（委托给 executor）"""
        return self.executor.user_id

    @property
    def agent_profile(self):
        """获取 AgentProfile（委托给 executor）"""
        return self.executor.agent_profile

    async def chat(self, messages: List[Dict], stream: bool = True) -> AsyncGenerator[str, None]:
        """对话入口，自动管理上下文和工具调用"""
        # 1. 检查是否需要压缩（跳过内部调用，防止递归）
        total_tokens = self.executor._estimate_tokens(messages)
        if total_tokens > CONTEXT_LIMIT and not self.executor._skip_compact:
            messages = await self.executor._compact_context(messages)

        # 2. 调用 LLM（带工具）
        tool_definitions = self.executor._get_tool_definitions()

        full_response = ""
        async for chunk in llm_service.chat(
            messages=messages,
            provider=settings.AGENT_LLM_PROVIDER,
            model=settings.AGENT_LLM_MODEL,
            stream=stream,
            request_type="agent_chat"
        ):
            full_response += chunk

        yield full_response

    async def chat_with_tools(self, messages: List[Dict]) -> AsyncGenerator[Step, None]:
        """带工具调用的对话（流式），委托 AgentExecutor 执行"""
        async for step in self.executor.chat_with_tools(messages):
            yield step

    async def execute_tool(self, tool_name: str, arguments: Dict) -> str:
        """执行工具调用（异步），委托 AgentExecutor 执行"""
        return await self.executor.execute_tool(tool_name, arguments)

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
