"""
Agent 核心服务
处理对话、上下文管理、工具调用
"""

import os
import json
import logging
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple, AsyncGenerator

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
        self._skip_compact = False  # 防止 pre_compact_memory_save 递归调用 compact
    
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
            
            async for event in llm_service.chat_with_tools_stream(
                messages=working_messages,
                provider=settings.AGENT_LLM_PROVIDER,
                model=settings.AGENT_LLM_MODEL,
                tools=tool_definitions
            ):
                if event["type"] == "token":
                    # 流式输出文本片段
                    full_content += event["content"]
                    yield Step(step_type="token", content=event["content"])
                
                elif event["type"] == "done":
                    # 流结束，获取完整信息
                    tool_calls = event.get("tool_calls")
                    full_content = event.get("content", full_content)
            
            if not tool_calls:
                # 没有工具调用，流式输出已完成，返回
                return

            # 有工具调用，执行工具
            # 先添加 assistant 消息（带 tool_calls）
            working_messages.append({
                "role": "assistant",
                "content": full_content if full_content else None,
                "tool_calls": tool_calls
            })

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
                except json.JSONDecodeError:
                    args = {}

                # 执行工具
                tool_result = self.execute_tool(func_name, args)

                # 发送工具结果步骤（简洁提示）
                result_preview = tool_result[:200] + "..." if len(tool_result) > 200 else tool_result
                yield Step(
                    step_type="tool_result",
                    content=f"✅ 完成: {result_preview}",
                    tool_name=func_name,
                    tool_result=tool_result
                )

                # 将工具结果添加为消息
                working_messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": func_name,
                    "content": tool_result
                })

        # 超过最大轮次，返回提示
        yield Step(step_type="final", content="抱歉，工具调用次数过多，请简化请求。")

    def _estimate_tokens(self, messages: List[Dict]) -> int:
        """简单估算 token 数量（按字符数/4 估算）"""
        total = 0
        for msg in messages:
            total += len(json.dumps(msg)) // 4
        return total

    async def _compact_context(self, messages: List[Dict]) -> List[Dict]:
        """压缩上下文：使用 MessageCompactor 保留最近 N 轮 + 历史摘要

        流程：
        1. 调用 pre_compact_memory_save() 要求 Agent 保存重要信息到 memory/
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
        """追加内容到 memory.md"""
        memory_file = os.path.join(self.workspace_root, "agent", "memory.md")
        try:
            os.makedirs(os.path.dirname(memory_file), exist_ok=True)
            existing = ""
            if os.path.exists(memory_file):
                with open(memory_file, "r", encoding="utf-8") as f:
                    existing = f.read()
            with open(memory_file, "w", encoding="utf-8") as f:
                f.write(existing + content)
        except Exception as e:
            logger.error(f"[AgentService] 追加记忆失败: {e}")

    def _build_tools_prompt(self) -> str:
        """构建工具使用提示"""
        return """【可用工具】
你可以通过以下格式调用工具：

1. 读取文件: `file_read(path="文件路径")`
2. 写入文件: `file_write(path="文件路径", content="内容")`
3. 列出目录: `file_list(dir="目录路径")`
4. 删除文件: `file_delete(path="文件路径")`
5. 执行命令: `bash(command="命令")` (白名单: mkdir, ls, cat, grep, find, head, tail, wc, echo, pwd, cd, cp, mv, rm)
6. 网页搜索: `web_search(query="搜索内容")`
7. 切换模式: `switch_mode(mode="learning|code")`
8. 启动子Agent: `spawn_subagent(model="模型名", reasoning_effort="思考强度", task="任务描述", image_path="可选图片路径")`
9. 创建分享链接: `create_share_link(path="文件路径", mode="share")`
10. 保存记忆: `memory_save(content="记忆内容", section_title="标题")`

注意：
- 文件操作限制在 workspace 目录内
- 不能操作 agent/ 目录
- bash 命令有白名单限制
- memory_save 用于保存重要信息到每日记忆，确保跨会话连续性
"""

    def _get_tool_definitions(self) -> List[Dict]:
        """返回工具定义列表（用于 OpenAI 格式的 function calling）"""
        return [
            {
                "type": "function",
                "function": {
                    "name": "file_read",
                    "description": "读取 workspace 目录下的文件",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "file_write",
                    "description": "写入内容到 workspace 目录下的文件",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "file_list",
                    "description": "列出 workspace 目录下的文件",
                    "parameters": {"type": "object", "properties": {"dir": {"type": "string"}}}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "file_delete",
                    "description": "删除 workspace 目录下的文件（禁止删除 agent/ 目录）",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "执行 bash 命令。支持：mkdir, ls, cat, grep, find, head, tail, wc, echo, pwd, cd, cp, mv, rm, python3（在沙箱中执行Python代码，支持 python3 -c \"code\" 单行执行和 python3 script.py 脚本执行，可访问 /workspace/ 目录下的文件）",
                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "python_background",
                    "description": "在后台持续运行 Python 代码，返回 task_id",
                    "parameters": {"type": "object", "properties": {"code": {"type": "string", "description": "Python 代码"}, "name": {"type": "string", "description": "任务名称（可选）"}, "port": {"type": "number", "description": "监听端口（可选）"}}, "required": ["code"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "python_task_list",
                    "description": "列出所有后台 Python 任务",
                    "parameters": {"type": "object", "properties": {}}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "python_task_stop",
                    "description": "停止后台 Python 任务",
                    "parameters": {"type": "object", "properties": {"task_id": {"type": "string", "description": "任务ID"}}, "required": ["task_id"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "python_task_output",
                    "description": "获取后台 Python 任务的输出",
                    "parameters": {"type": "object", "properties": {"task_id": {"type": "string", "description": "任务ID"}, "lines": {"type": "number", "description": "输出行数，默认50"}}, "required": ["task_id"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "web_search",
                    "description": "网页搜索，支持三级搜索服务: minimal(极简~1s原始结果) / advanced(高级~15s LLM总结) / research(研究~40s深度分析) / auto(自动选择)",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "搜索关键词"},
                            "level": {"type": "string", "enum": ["minimal", "advanced", "research", "auto"], "description": "搜索级别，默认 auto"}
                        },
                        "required": ["query"]
                    }
                }
            },
            # 暂时注释掉 multi_web_search，保留三级搜索 web_search
            # {
            #     "type": "function",
            #     "function": {
            #         "name": "multi_web_search",
            #         "description": "多引擎并行网页搜索，同时查询 Kimi + Bing CN + DuckDuckGo，聚合去重后返回，覆盖率更高",
            #         "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "搜索关键词"}, "count": {"type": "number", "description": "返回结果数量上限，默认8"}}, "required": ["query"]}
            #     }
            # },
            {
                "type": "function",
                "function": {
                    "name": "switch_mode",
                    "description": "切换 Agent 工作模式",
                    "parameters": {"type": "object", "properties": {"mode": {"type": "string", "enum": ["learning", "code"]}, "reason": {"type": "string"}}, "required": ["mode"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "schedule_reminder",
                    "description": "创建定时提醒，支持时间格式：HH:MM（如 07:30）、YYYY-MM-DD HH:MM（如 2024-04-08 09:00）、in N minutes",
                    "parameters": {"type": "object", "properties": {"content": {"type": "string", "description": "提醒内容"}, "time_str": {"type": "string", "description": "时间字符串，如 07:30、2024-04-08 09:00、in 30 minutes"}}, "required": ["content", "time_str"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "list_reminders",
                    "description": "列出用户所有待执行的定时提醒",
                    "parameters": {"type": "object", "properties": {}}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "cancel_reminder",
                    "description": "取消一个定时提醒",
                    "parameters": {"type": "object", "properties": {"task_id": {"type": "string", "description": "提醒任务的ID"}}, "required": ["task_id"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "end_conversation",
                    "description": "结束当前对话并保存会话上下文到数据库。无需任何参数",
                    "parameters": {"type": "object", "properties": {}}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "memory_save",
                    "description": "保存重要信息到每日记忆文件（memory/YYYY-MM-DD.md）。用于在上下文压缩前保存关键内容，确保跨会话连续性。建议保存：当前任务进展、已完成决策、重要工具调用结果。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string", "description": "要保存的记忆内容"},
                            "section_title": {"type": "string", "description": "小节标题（可选），如 '当前状态'、'已完成工作'"}
                        },
                        "required": ["content"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "list_conversations",
                    "description": "列出用户的历史会话，包含话题和摘要信息",
                    "parameters": {"type": "object", "properties": {}}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "load_conversation",
                    "description": "加载指定会话ID的历史对话上下文",
                    "parameters": {"type": "object", "properties": {"session_id": {"type": "string", "description": "会话ID"}}, "required": ["session_id"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "generate_summary",
                    "description": "为一段对话生成简洁的摘要",
                    "parameters": {"type": "object", "properties": {"messages_json": {"type": "string", "description": "JSON序列化的消息列表"}}, "required": ["messages_json"]}
                }
            },
            # 暂时注释掉 analyze_intent，容易误用
            # {
            #     "type": "function",
            #     "function": {
            #         "name": "analyze_intent",
            #         "description": "分析用户输入意图，判断是否想继续某个之前的会话",
            #         "parameters": {"type": "object", "properties": {"user_input": {"type": "string", "description": "用户当前输入"}}, "required": ["user_input"]}
            #     }
            # },
            {
                "type": "function",
                "function": {
                    "name": "search_sessions",
                    "description": "搜索历史会话，根据关键词查找相关的会话记录",
                    "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "搜索关键词"}}, "required": ["query"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "auto_suggest_session",
                    "description": "自动分析用户输入并在需要时建议加载相关会话（内部使用）",
                    "parameters": {"type": "object", "properties": {"user_input": {"type": "string", "description": "用户当前输入"}}, "required": ["user_input"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "spawn_subagent",
                    "description": "启动子Agent处理任务。通用问题解决工具，支持文本和图片输入。model支持\"auto\"智能推荐。详见 /public/feclaw/tools/spawn_subagent.md",
                    "parameters": {"type": "object", "properties": {"model": {"type": "string", "description": "模型: \"auto\"(智能推荐) 或 doubao-lite(快速) 或 doubao-pro(复杂任务)。传入\"auto\"会根据任务关键词自动选择最优模型"}, "reasoning_effort": {"type": "string", "description": "思考强度: high/medium/low 或 null（model=\"auto\"时会自动设置）"}, "task": {"type": "string", "description": "任务描述"}, "image_path": {"type": "string", "description": "VFS图片路径（可选）"}, "custom_system_prompt": {"type": "string", "description": "自定义系统提示词（可选）"}, "preset_role": {"type": "string", "description": "预置角色: code_review/data_analysis等（可选）"}, "timeout_seconds": {"type": "integer", "description": "超时时间（秒），默认600秒。简单任务可设60-120秒"}, "max_retries": {"type": "integer", "description": "最大重试次数，默认0。网络不稳定时可设1-2"}, "include_stats": {"type": "boolean", "description": "是否在结果中包含执行统计（耗时、模型等），默认false"}, "summarize_output": {"type": "boolean", "description": "是否对超长输出自动生成摘要，默认false。输出超过2000字符时自动生成精简摘要，节省上下文空间"}}, "required": ["model", "reasoning_effort", "task"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "list_subagent_roles",
                    "description": "列出所有可用的预置子Agent角色（代码审查、数据分析、内容创作等）",
                    "parameters": {"type": "object", "properties": {}}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "create_share_link",
                    "description": "创建文件分享链接",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "VFS文件路径，如 workspace/output/test.2dggb"}, "mode": {"type": "string", "description": "分享模式：share（生成hash链接）或 path（路径映射）", "default": "share"}}, "required": ["path"]}
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "generate_totp",
                    "description": "生成一次性登录码（用于登录静态网站文件管理器）。当用户想要访问工作区文件管理界面时调用此工具。",
                    "parameters": {"type": "object", "properties": {"description": {"type": "string", "description": "登录用途描述", "default": "登录工作区"}}, "required": []}
                }
            }
        ]

    def execute_tool(self, tool_name: str, arguments: Dict) -> str:
        """执行工具调用"""
        # 调试：写入文件确认 execute_tool 被调用
        import datetime
        with open("/tmp/execute_tool_debug.txt", "a") as f:
            f.write(f"\n=== {datetime.datetime.now()} ===\n")
            f.write(f"execute_tool CALLED: tool_name={tool_name}\n")
            f.write(f"arguments={arguments}\n")
        
        # 参数映射：OpenAI 格式到本地格式
        arg_mapping = {
            "file_read": ["path"],
            "file_write": ["path", "content"],
            "file_list": ["dir"],
            "file_delete": ["path"],
            "bash": ["command"],
            "web_search": ["query", "level"],
            "multi_web_search": ["query", "count"],
            "switch_mode": ["mode", "reason"],
            "schedule_reminder": ["content", "time_str"],
            "list_reminders": [],
            "cancel_reminder": ["task_id"],
            "end_conversation": [],
            "memory_save": ["content", "section_title"],
            "list_conversations": [],
            "load_conversation": ["session_id"],
            "generate_summary": ["messages_json"],
            "analyze_intent": ["user_input"],
            "search_sessions": ["query"],
            "auto_suggest_session": ["user_input"],
            "spawn_subagent": ["model", "reasoning_effort", "task", "image_path", "custom_system_prompt", "preset_role", "timeout_seconds", "max_retries", "include_stats", "summarize_output"],
            "create_share_link": ["path", "mode"],
            "generate_totp": ["description"],
            "python_background": ["code", "name", "port"],
            "python_task_list": [],
            "python_task_stop": ["task_id"],
            "python_task_output": ["task_id", "lines"]
        }

        # list_subagent_roles 不需要参数映射（无参数工具）
        if tool_name == "list_subagent_roles":
            result = self.tools.list_subagent_roles()
            result_str = result if isinstance(result, str) else json.dumps(result)
            # P0-Tool-Result-Budget: 截断超大工具结果
            return self.tools._truncate_tool_result(
                result=result_str,
                tool_name=tool_name,
                tool_args={}
            )

        if not hasattr(self.tools, tool_name):
            return f"Error: 未知工具 {tool_name}"

        method = getattr(self.tools, tool_name)
        try:
            # 过滤参数
            valid_args = {}
            for key in arg_mapping.get(tool_name, []):
                if key in arguments:
                    valid_args[key] = arguments[key]

            result = method(**valid_args)

            # 处理 async 方法返回的 coroutine
            import asyncio
            import inspect
            if inspect.iscoroutine(result):
                # 在新的事件循环中运行
                result = asyncio.run(result)

            result_str = result if isinstance(result, str) else json.dumps(result)

            # P0-Tool-Result-Budget: 截断超大工具结果
            # 超过 50KB 的结果保存到 VFS，仅保留 2KB 预览
            result_str = self.tools._truncate_tool_result(
                result=result_str,
                tool_name=tool_name,
                tool_args=valid_args
            )

            return result_str
        except Exception as e:
            return f"Error: {e}"

    def _parse_and_execute_tools(self, response: str) -> Optional[str]:
        """解析响应中的工具调用并执行"""
        import re

        # 简化的工具调用解析：匹配 `tool_name(arg1="value1", arg2="value2")` 格式
        pattern = r'(\w+)\(([^)]*)\)'
        matches = re.findall(pattern, response)

        results = []
        for tool_name, args_str in matches:
            # 包含所有需要的工具
            if tool_name not in ["file_read", "file_write", "file_list", "file_delete", "bash", "web_search", "multi_web_search", "switch_mode", "spawn_subagent", "create_share_link", "end_conversation", "memory_save", "list_conversations", "load_conversation", "search_sessions", "python_background", "python_task_list", "python_task_stop", "python_task_output", "list_subagent_roles", "generate_totp"]:
                continue

            # 解析参数
            args = {}
            arg_pattern = r'(\w+)=(["\'])(.*?)\2'
            for match in re.finditer(arg_pattern, args_str):
                args[match.group(1)] = match.group(3)

            if args:
                result = self.execute_tool(tool_name, args)
                results.append(f"[{tool_name}] {result}")

        return "\n".join(results) if results else None
