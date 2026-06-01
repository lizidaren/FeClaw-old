"""
Session Memory Service — 会话记忆后台提取器

参考 Claude Code v2.1.88 的 Session Memory 架构：
- 阈值判断：消息数 / 工具调用数达到阈值时触发提取
- 提取执行：用受限工具集调用 LLM，读完现有笔记后写入更新
- 非阻塞：通过 asyncio.create_task 在后台运行，不影响主对话流
"""

import asyncio
import json
import logging
import time
from typing import List, Dict, Optional, Any

from config import settings
from services.session_memory_tools import (
    SESSION_MEMORY_TOOL_SCHEMAS,
    SESSION_MEMORY_FILE_PATH,
    execute_session_memory_read,
    execute_session_memory_write,
)

logger = logging.getLogger(__name__)


# ── 阈值配置 ──────────────────────────────────────────────

class SessionMemoryConfig:
    MIN_MESSAGES_TO_INIT = 3          # 至少 N 条消息后开始首次提取
    MIN_MESSAGES_BETWEEN_UPDATES = 3  # 每 N 轮新消息触发一次更新
    MIN_TOOL_CALLS_BETWEEN_UPDATES = 3  # 或每 N 次工具调用触发（预留）

    # 自然断点：最后一条助手回复未触发工具调用且
    # 新消息累积超过本阈值时也触发
    NATURAL_BREAK_MIN_MESSAGES = 2


# ── 提取提示词 ────────────────────────────────────────────

EXTRACTION_SYSTEM_PROMPT = """你是一个会话记忆助手。请分析以下对话，提取需要长期记住的关键信息，
更新到 session_memory.md 文件中。

## 提取原则
1. 用户偏好和说话风格（喜好、厌恶、语气偏好）
2. 重要决策及其理由
3. 正在进行中的任务和进展
4. 用户的修正和反馈（什么做对了、什么做错了）
5. 需要跨会话保留的上下文

## 操作步骤
1. 先用 session_memory_read 读取现有笔记
2. 分析近期对话，提取关键信息
3. 用 session_memory_write 写入合并后的完整笔记

## 输出要求
- 使用 session_memory_write 写入 /workspace/agent/session_memory.md
- 保持笔记结构化（按类别分节）
- 与现有笔记合并，不要保存重复信息
- 删除已明确过时的信息
- 用 Markdown 格式，简洁清晰"""


# ── 蒸馏提示词 ────────────────────────────────────────────

DISTILL_SYSTEM_PROMPT = """你是一个记忆整理助手。请将下方"会话笔记"中的信息合并到"长期记忆"中。

合并原则：
1. 将会话笔记中有价值的信息合并到长期记忆对应的分类下
2. 避免重复：如果长期记忆中已有相同内容，跳过
3. 更新过时内容：如果会话笔记中的新信息覆盖了旧信息，替换之
4. 保持长期记忆的格式和风格
5. 会话笔记中不重要或已过时的内容不要合并

输出要求：
- 先用 file_read 读取 /workspace/agent/memory.md
- 再用 file_write 写入合并后的完整长期记忆内容"""


# ── 蒸馏触发间隔 ──────────────────────────────────────────

DISTILL_INTERVAL = 5  # 每 N 次提取后触发一次蒸馏

# 模块级提取计数器（按 agent_hash 分组）
_extraction_counts: Dict[str, int] = {}


class SessionMemoryService:
    """会话记忆提取服务 — 轻量级 SubAgent"""

    def __init__(self, agent_hash: str):
        self.agent_hash = agent_hash
        self._reflection_lock = asyncio.Lock()
        self.pending_correction: Optional[Dict] = None  # {short_desc, topic, msg_count, consumed}

    # ── 阈值判断 ──────────────────────────────────────────

    @staticmethod
    def should_extract(
        messages: List[Dict],
        is_initialized: bool,
        last_extract_msg_index: int = 0,
        tool_calls_since: int = 0,
    ) -> Dict[str, Any]:
        """
        判断是否应触发会话记忆提取。

        Returns:
            {
                "should_extract": bool,
                "reason": str,          # 触发原因（用于日志）
                "new_msg_count": int,   # 新增消息数
                "initialized": bool,    # 是否已初始化
            }
        """
        current_msg_count = len(messages)
        new_msg_count = current_msg_count - last_extract_msg_index

        # 未初始化：检查消息数是否达到首次提取阈值
        if not is_initialized:
            if current_msg_count >= SessionMemoryConfig.MIN_MESSAGES_TO_INIT:
                return {
                    "should_extract": True,
                    "reason": f"首次提取：消息数 {current_msg_count} >= {SessionMemoryConfig.MIN_MESSAGES_TO_INIT}",
                    "new_msg_count": current_msg_count,
                    "initialized": False,
                }
            return {
                "should_extract": False,
                "reason": f"消息不足：{current_msg_count} < {SessionMemoryConfig.MIN_MESSAGES_TO_INIT}",
                "new_msg_count": current_msg_count,
                "initialized": False,
            }

        # 已初始化：检查新消息数 + 工具调用数
        if new_msg_count >= SessionMemoryConfig.MIN_MESSAGES_BETWEEN_UPDATES:
            if tool_calls_since >= SessionMemoryConfig.MIN_TOOL_CALLS_BETWEEN_UPDATES:
                return {
                    "should_extract": True,
                    "reason": f"增量更新：新消息 {new_msg_count} >= {SessionMemoryConfig.MIN_MESSAGES_BETWEEN_UPDATES}，工具调用 {tool_calls_since} >= {SessionMemoryConfig.MIN_TOOL_CALLS_BETWEEN_UPDATES}",
                    "new_msg_count": new_msg_count,
                    "initialized": True,
                }

            # 自然断点：最后一条助手回复没有工具调用
            last_assistant_has_tool_calls = SessionMemoryService._last_assistant_looks_like_tool_chain(messages)
            if not last_assistant_has_tool_calls and new_msg_count >= SessionMemoryConfig.NATURAL_BREAK_MIN_MESSAGES:
                return {
                    "should_extract": True,
                    "reason": f"自然断点：最后助手回复无工具调用，新消息 {new_msg_count} >= {SessionMemoryConfig.NATURAL_BREAK_MIN_MESSAGES}",
                    "new_msg_count": new_msg_count,
                    "initialized": True,
                }

        return {
            "should_extract": False,
            "reason": f"增量不足：新消息 {new_msg_count}，工具调用 {tool_calls_since}",
            "new_msg_count": new_msg_count,
            "initialized": True,
        }

    @staticmethod
    def _last_assistant_looks_like_tool_chain(messages: List[Dict]) -> bool:
        """启发式判断：最后一条 assistant 消息是否是工具调用链的中间产物。

        工具调用链中的 assistant 回复通常较短（如 "好的，让我来搜索一下"），
        而最终回复通常较长。如果最后一条 assistant 内容 < 100 字符，
        很可能是工具调用过渡消息。
        """
        for msg in reversed(messages):
            if msg.get("role") == "assistant":
                content = msg.get("content", "")
                if isinstance(content, str) and len(content) < 100:
                    return True
                return False
        return False

    # ── 记忆文件是否已存在 ────────────────────────────────

    def is_memory_initialized(self) -> bool:
        """检查 session_memory.md 是否已有内容"""
        content = execute_session_memory_read(self.agent_hash)
        if content and not content.startswith("(空") and not content.startswith("Error"):
            return True
        return False

    # ── 提取执行 ──────────────────────────────────────────

    async def extract(self, messages: List[Dict]) -> bool:
        """
        执行会话记忆提取。

        Args:
            messages: 对话消息列表 [{"role": ..., "content": ...}, ...]

        Returns:
            True if extraction succeeded, False otherwise
        """
        t0 = time.time()
        success = False

        try:
            async with asyncio.timeout(60):
                success = await self._extract_impl(messages, t0)
        except asyncio.TimeoutError:
            elapsed = time.time() - t0
            logger.error("[SessionMemory] Extraction timeout after %.1fs", elapsed)
            return False
        except Exception as e:
            elapsed = time.time() - t0
            logger.error("[SessionMemory] Extraction failed in %.1fs: %s", elapsed, e, exc_info=True)
            return False

        if success:
            asyncio.create_task(self._run_reflection(messages))

        return success

    async def _extract_impl(self, messages: List[Dict], t0: float) -> bool:
        """extract 的实际实现（在 timeout 上下文中运行）"""
        from services.llm_service import llm_service

        # 1. 读取现有记忆
        current_memory = execute_session_memory_read(self.agent_hash)

        # 2. 构建对话文本（取最后 10 条消息）
        recent_messages = messages[-10:] if len(messages) > 10 else messages
        conversation_text = self._format_conversation(recent_messages)

        # 3. 构建完整消息
        system_prompt = EXTRACTION_SYSTEM_PROMPT
        if current_memory and not current_memory.startswith("(空"):
            system_prompt += f"\n\n## 现有会话笔记\n{current_memory}"
        else:
            system_prompt += "\n\n## 现有会话笔记\n(空 — 这是首次提取)"

        extraction_messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"## 近期对话\n\n{conversation_text}\n\n请按照操作步骤读取现有笔记后更新 session_memory.md。"},
        ]

        # 4. 调用 LLM（带受限工具集），最多 3 轮
        max_rounds = 3
        for round_num in range(max_rounds):
            response = await llm_service.chat_with_tools(
                messages=extraction_messages,
                tools=SESSION_MEMORY_TOOL_SCHEMAS,
                request_type="session_memory",
            )

            tool_calls = response.get("tool_calls")
            content = response.get("content", "")

            if not tool_calls:
                # 无工具调用 → LLM 返回纯文本（不可用，因为没有实际写入）
                logger.warning(
                    "[SessionMemory] LLM returned no tool_calls in round %d, content preview: %s",
                    round_num, content[:200]
                )
                break

            # 执行工具调用并收集结果
            tool_results = []
            for tc in tool_calls:
                func_name = tc.get("function", {}).get("name", "")
                args_str = tc.get("function", {}).get("arguments", "{}")

                try:
                    args = json.loads(args_str)
                except json.JSONDecodeError:
                    args = {}

                if func_name == "session_memory_read":
                    result = execute_session_memory_read(self.agent_hash)
                elif func_name == "session_memory_write":
                    mem_content = args.get("content", "")
                    result = execute_session_memory_write(self.agent_hash, mem_content)
                    logger.info(
                        "[SessionMemory] Write result: %s",
                        result[:100]
                    )
                else:
                    result = f"Error: 未知工具 {func_name}"

                tool_results.append((tc, func_name, result))

            # 统一添加 assistant 消息（在所有工具调用之后，只添加一次）
            extraction_messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": tool_calls,
            })

            # 再添加 tool 结果消息
            for tc, func_name, result in tool_results:
                extraction_messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "name": func_name,
                    "content": result,
                })

                if func_name == "session_memory_write":
                    elapsed = time.time() - t0
                    logger.info(
                        "[SessionMemory] Extraction complete in %.1fs (rounds=%d)",
                        elapsed, round_num + 1
                    )
                    return True

        elapsed = time.time() - t0
        logger.warning("[SessionMemory] Extraction did not complete successfully in %.1fs", elapsed)
        return False

    @staticmethod
    def _format_conversation(messages: List[Dict]) -> str:
        """将消息列表格式化为可读对话文本"""
        lines = []
        for msg in messages:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            if not isinstance(content, str):
                # 多模态消息，提取文本部分
                if isinstance(content, list):
                    text_parts = [
                        item.get("text", "") for item in content
                        if isinstance(item, dict) and item.get("type") == "text"
                    ]
                    content = " ".join(text_parts)
                else:
                    content = str(content)

            if role == "user":
                lines.append(f"用户: {content}")
            elif role == "assistant":
                # 截断过长的助手消息
                if len(content) > 1000:
                    content = content[:1000] + "...(截断)"
                lines.append(f"助手: {content}")
            elif role == "tool":
                # 跳过工具结果，减少 prompt 开销
                preview = content[:200] + "..." if len(content) > 200 else content
                lines.append(f"[工具结果]: {preview}")
            else:
                lines.append(f"[{role}]: {content}")
        return "\n\n".join(lines)

    # ── Reflection 触发 ───────────────────────────────────

    async def _run_reflection(self, messages: List[Dict]):
        """在 Session Memory 提取成功后，异步触发 Reflection 事实核查"""
        if self._reflection_lock.locked():
            logger.debug("[SessionMemory] Reflection skipped: previous run still in progress")
            return

        async with self._reflection_lock:
            try:
                from services.reflection_service import ReflectionService

                svc = ReflectionService(self.agent_hash)

                # 传入旧 pending_correction 作为上下文
                previous_correction = (
                    self.pending_correction["short_desc"]
                    if self.pending_correction else None
                )
                result = await svc.check_session_memory(messages, previous_correction)

                current_count = len(messages)

                # 覆盖策略：只有新结果消息更多才覆盖旧的 pending
                if self.pending_correction and current_count <= self.pending_correction.get("msg_count", 0):
                    logger.debug(
                        "[SessionMemory] Reflection result discarded: "
                        "current msg_count=%d <= pending msg_count=%d",
                        current_count, self.pending_correction["msg_count"]
                    )
                    return

                # 日志完整结果（调试用）
                logger.info(
                    "[SessionMemory] Reflection result: %s",
                    json.dumps({k: v for k, v in result.items() if k != "detail"}, ensure_ascii=False)
                )

                if result.get("has_errors"):
                    self.pending_correction = {
                        "short_desc": result["short_desc"],
                        "topic": result["topic"],
                        "msg_count": current_count,
                        "consumed": False,
                    }
                    logger.info(
                        "[SessionMemory] Reflection found error: topic=%s, short_desc=%s",
                        result.get("topic"), result.get("short_desc")
                    )
                else:
                    # 无错误 → 清除旧 pending（前一轮错误发现被推翻）
                    if self.pending_correction:
                        logger.info(
                            "[SessionMemory] Reflection cleared previous pending_correction (topic=%s)",
                            self.pending_correction.get("topic")
                        )
                    self.pending_correction = None

            except Exception as e:
                logger.error("[SessionMemory] Reflection error: %s", e, exc_info=True)

    # ── 蒸馏到长期记忆 ────────────────────────────────────

    async def maybe_distill_to_longterm(self, messages: List[Dict]) -> bool:
        """检查是否需要蒸馏，如需要则蒸馏"""
        # 递增提取计数器
        _extraction_counts[self.agent_hash] = _extraction_counts.get(self.agent_hash, 0) + 1
        count = _extraction_counts[self.agent_hash]

        if count % DISTILL_INTERVAL == 0:
            logger.info(
                "[SessionMemory] Triggering distill (extraction count=%d, interval=%d)",
                count, DISTILL_INTERVAL
            )
            return await self._do_distill(messages)

        logger.debug(
            "[SessionMemory] Skipping distill (extraction count=%d, interval=%d)",
            count, DISTILL_INTERVAL
        )
        return False

    async def _do_distill(self, messages: List[Dict]) -> bool:
        """执行蒸馏：读取会话笔记和长期记忆，合并后写入长期记忆"""
        try:
            from services.llm_service import llm_service

            # 读取会话笔记
            session_memory_content = execute_session_memory_read(self.agent_hash)
            if not session_memory_content or session_memory_content.startswith("(空"):
                logger.info("[SessionMemory] Distill skipped: session memory is empty")
                return False

            # 读取长期记忆
            from services.session_memory_tools import MAX_SESSION_MEMORY_SIZE
            from services.virtual_filesystem import VirtualFileSystem
            vfs = VirtualFileSystem(agent_hash=self.agent_hash)
            memory_path = "/workspace/agent/memory.md"
            current_memory = vfs.cat(memory_path)
            if current_memory.startswith("Error:"):
                current_memory = ""

            # 构建提示词
            distill_messages = [
                {"role": "system", "content": DISTILL_SYSTEM_PROMPT},
                {"role": "user", "content": (
                    "## 会话笔记（来源：/workspace/agent/session_memory.md）\n\n"
                    f"{session_memory_content}\n\n"
                    "## 现有长期记忆（/workspace/agent/memory.md）\n\n"
                    f"{current_memory if current_memory else '(空)'}\n\n"
                    "请先读取现有长期记忆文件，再将会话笔记中有价值的信息合并写入。"
                )},
            ]

            # 蒸馏用的受限工具集：只读 memory.md，只写 memory.md
            distill_tools = [
                {
                    "type": "function",
                    "function": {
                        "name": "file_read",
                        "description": f"读取长期记忆文件 {memory_path}",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {
                                    "type": "string",
                                    "description": "要读取的文件路径",
                                }
                            },
                            "required": ["path"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "file_write",
                        "description": f"写入长期记忆文件 {memory_path}（覆写）",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {
                                    "type": "string",
                                    "description": "要写入的文件路径",
                                },
                                "content": {
                                    "type": "string",
                                    "description": "要写入的完整文件内容",
                                },
                            },
                            "required": ["path", "content"],
                        },
                    },
                },
            ]

            # 调用 LLM（最多 2 轮）
            try:
                async with asyncio.timeout(60):
                    for round_num in range(2):
                        response = await llm_service.chat_with_tools(
                            messages=distill_messages,
                            tools=distill_tools,
                            request_type="session_memory_distill",
                        )

                        tool_calls = response.get("tool_calls")
                        content = response.get("content", "")

                        if not tool_calls:
                            logger.warning(
                                "[SessionMemory] Distill LLM returned no tool_calls in round %d",
                                round_num
                            )
                            break

                        # 收集工具结果
                        tool_results = []
                        for tc in tool_calls:
                            func_name = tc.get("function", {}).get("name", "")
                            args_str = tc.get("function", {}).get("arguments", "{}")
                            try:
                                args = json.loads(args_str)
                            except json.JSONDecodeError:
                                args = {}

                            if func_name == "file_read":
                                path = args.get("path", memory_path)
                                if path not in (memory_path, SESSION_MEMORY_FILE_PATH):
                                    result = f"Error: 不允许读取 {path}，只允许 {SESSION_MEMORY_FILE_PATH} 和 {memory_path}"
                                else:
                                    result = vfs.cat(path)
                            elif func_name == "file_write":
                                path = args.get("path", memory_path)
                                if path != memory_path:
                                    result = f"Error: 不允许写入 {path}，只允许写入 {memory_path}"
                                else:
                                    write_content = args.get("content", "")
                                    if len(write_content.encode("utf-8")) > MAX_SESSION_MEMORY_SIZE * 5:
                                        result = f"Error: 内容过大"
                                    else:
                                        result = vfs.echo(write_content, path, append=False)
                                logger.info("[SessionMemory] Distill write result: %s", result[:100])
                            else:
                                result = f"Error: 未知工具 {func_name}"

                            tool_results.append((tc, func_name, result))

                        # 统一添加 assistant 消息
                        distill_messages.append({
                            "role": "assistant",
                            "content": content or None,
                            "tool_calls": tool_calls,
                        })

                        # 添加 tool 结果
                        wrote = False
                        for tc, func_name, result in tool_results:
                            distill_messages.append({
                                "role": "tool",
                                "tool_call_id": tc.get("id", ""),
                                "name": func_name,
                                "content": result,
                            })
                            if func_name == "file_write" and not result.startswith("Error"):
                                wrote = True

                        if wrote:
                            logger.info("[SessionMemory] Distill completed successfully")
                            return True

                logger.warning("[SessionMemory] Distill did not complete successfully")
                return False

            except asyncio.TimeoutError:
                logger.error("[SessionMemory] Distill timeout")
                return False

        except Exception as e:
            logger.error("[SessionMemory] Distill error: %s", e, exc_info=True)
            return False
