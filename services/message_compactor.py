"""
消息压缩器（Message Compactor）
使用 LLM 对长对话历史进行摘要压缩，保留关键信息同时减少 token 消耗。

功能：
1. pre_compact_memory_save() - 压缩前要求 Agent 保存重要信息到 memory/
2. compact() - 执行对话压缩
"""

import json
import math
import logging
from datetime import datetime
from typing import List, Dict, Any, Optional

from services.llm_service import llm_service

logger = logging.getLogger(__name__)

# 默认 LLM 提供商（用于摘要）
DEFAULT_SUMMARY_PROVIDER = "deepseek"
DEFAULT_SUMMARY_MODEL = "deepseek-chat"


class MessageCompactor:
    """
    对话历史压缩器。

    算法：
    1. 保留最近 max_recent 条消息（不压缩）
    2. 对更早的消息按时间顺序分成若干组
    3. 每组用 LLM 提取关键信息，生成摘要
    4. 组装：最近消息 + 摘要压缩块

    压缩质量优先，摘要包含：
    - 用户意图和目标
    - 已完成的工作
    - 关键工具调用结果
    - 当前状态
    """

    def __init__(
        self,
        max_recent: int = 20,
        max_tokens: int = 80000,
        compression_ratio: float = 0.3,
        summary_provider: str = DEFAULT_SUMMARY_PROVIDER,
        summary_model: str = DEFAULT_SUMMARY_MODEL,
    ):
        """
        Args:
            max_recent: 保留最近 N 条消息不压缩（决定保留多少，不触发压缩）
            max_tokens: 触发压缩的上下文 token 上限（默认 80k）
            compression_ratio: 历史消息压缩后保留的比例（0.3 = 压缩到 30%）
            summary_provider: 摘要使用的 LLM 提供商
            summary_model: 摘要使用的模型
        """
        self.max_recent = max_recent
        self.max_tokens = max_tokens
        self.compression_ratio = compression_ratio
        self.summary_provider = summary_provider
        self.summary_model = summary_model

    def _estimate_tokens(self, messages: list[dict]) -> int:
        """估算消息列表的总 token 数（粗略估算）"""
        total = 0
        for msg in messages:
            content = msg.get('content', '')
            if isinstance(content, str):
                # 简单估算：中文约 2 chars/token，英文约 4 chars/token
                chinese_chars = sum(1 for c in content if '\u4e00' <= c <= '\u9fff')
                other_chars = len(content) - chinese_chars
                total += chinese_chars / 2 + other_chars / 4
            elif isinstance(content, list):
                # 多模态消息（图片+文本），图片估算为 1000 tokens
                for item in content:
                    if item.get('type') == 'image':
                        total += 1000
                    elif item.get('type') == 'text':
                        text = item.get('text', '')
                        chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
                        other_chars = len(text) - chinese_chars
                        total += chinese_chars / 2 + other_chars / 4
        return int(total)

    async def pre_compact_memory_save(
        self,
        messages: list[dict],
        agent: Any = None
    ) -> dict:
        """
        在压缩前，要求 Agent 保存重要信息到 memory/。

        通过向 Agent 发送内部消息，要求其使用 memory_save 工具保存关键上下文。
        检测 Agent 是否调用了 memory_save 工具来判断保存成功。

        Args:
            messages: 当前的完整消息列表
            agent: Agent 实例（需实现 chat_with_tools 方法）
                   如果为 None，则跳过预保存步骤（简单截断模式）

        Returns:
            {"saved": True/False, "summary": "..."}
            - saved=True: Agent 调用了 memory_save 工具保存记忆
            - saved=False: 跳过或失败，使用简单截断
        """
        logger.info("[MessageCompactor] Running pre_compact_memory_save...")

        if agent is None:
            logger.info("[MessageCompactor] No agent provided, skipping pre-compact save")
            return {"saved": False, "summary": "no_agent"}

        try:
            # 构建预压缩指令
            today = datetime.utcnow().strftime("%Y-%m-%d")
            instruction = f"""【上下文压缩预警】

对话历史即将被压缩以释放上下文空间。请在压缩前保存重要信息到每日记忆文件。

**请立即使用 `memory_save` 工具保存以下内容**：
1. 当前任务的进展和状态
2. 已完成的重要决策
3. 需要跨对话保留的工具调用结果（如文件内容、配置信息等）

**使用方式**：
```
memory_save(content="要保存的内容", section_title="当前状态")
```

可以多次调用保存不同类别的内容。保存完成后回复"已保存"。"""

            # 向 Agent 发送内部消息要求保存记忆
            internal_messages = list(messages)
            internal_messages.append({
                "role": "user",
                "content": instruction
            })

            logger.info("[MessageCompactor] Sending memory save request to agent...")
            response_text = ""
            memory_save_called = False

            try:
                # 调用 Agent（支持异步或同步）
                if hasattr(agent, 'chat_with_tools'):
                    # 异步 Agent with tools
                    async for chunk in agent.chat_with_tools(internal_messages):
                        if hasattr(chunk, 'content'):
                            response_text += chunk.content
                        elif isinstance(chunk, 'str'):
                            response_text += chunk
                        # 检测是否调用了 memory_save 工具
                        if hasattr(chunk, 'tool_name') and chunk.tool_name == 'memory_save':
                            memory_save_called = True
                        if hasattr(chunk, 'step_type') and chunk.step_type == 'tool_result':
                            # 检查工具结果中是否包含 memory_save 成功标记
                            if hasattr(chunk, 'tool_result') and 'OK: 已保存到 memory/' in str(chunk.tool_result):
                                memory_save_called = True
                elif hasattr(agent, 'chat'):
                    # 普通 Agent（无工具支持）
                    async for chunk in agent.chat(internal_messages, stream=False):
                        response_text += chunk
                else:
                    # 通过 llm_service 直接调用（无工具支持）
                    async for chunk in llm_service.chat(
                        messages=internal_messages,
                        provider=self.summary_provider,
                        model=self.summary_model,
                        stream=False
                    ):
                        response_text += chunk
            except Exception as e:
                logger.warning(f"[MessageCompactor] Agent memory save failed: {e}")
                return {"saved": False, "summary": str(e)}

            response_text = response_text.strip()

            # 检查是否成功保存
            # 方式1：检测到 memory_save 工具调用
            if memory_save_called:
                logger.info("[MessageCompactor] Agent called memory_save tool successfully")
                return {"saved": True, "summary": "memory_save tool called"}

            # 方式2：响应中包含"已保存"确认
            if "已保存" in response_text or "保存成功" in response_text:
                logger.info("[MessageCompactor] Agent confirmed memory saved via text")
                return {"saved": True, "summary": response_text[:200]}

            # 方式3：响应中包含 "OK"（兼容旧逻辑）
            if "OK" in response_text.upper() and len(response_text) < 200:
                logger.info("[MessageCompactor] Agent confirmed memory saved (legacy OK)")
                return {"saved": True, "summary": response_text}

            # 未检测到保存确认
            logger.info(f"[MessageCompactor] Agent response: {response_text[:100]}... (no save confirmation)")
            return {"saved": False, "summary": response_text[:200]}

        except Exception as e:
            logger.error(f"[MessageCompactor] pre_compact_memory_save error: {e}")
            return {"saved": False, "summary": str(e)}

    async def pre_compact_async(
        self,
        messages: list[dict],
        agent: Any = None
    ) -> dict:
        """
        异步版本的预压缩记忆保存。
        在压缩前要求 Agent 保存重要上下文到 memory/。

        Args:
            messages: 当前消息列表
            agent: Agent 实例

        Returns:
            {"saved": True/False, "summary": "..."}
        """
        return await self.pre_compact_memory_save(messages, agent)

    def compact(self, messages: list[dict], agent: Any = None) -> list[dict]:
        """
        压缩消息列表。

        流程：
        1. 检查是否需要压缩
        2. 调用 pre_compact_memory_save() 要求 Agent 保存重要信息
        3. 如果 Agent 未确认保存，使用简单截断模式
        4. 对历史消息分组并生成摘要
        5. 组装结果

        Args:
            messages: [{"role": "user"|"assistant"|"system"|"tool", "content": "...", ...}, ...]
            agent: Agent 实例（可选，用于预压缩记忆保存）
                   如果为 None 或 pre_compact 失败，使用简单截断

        Returns:
            压缩后的消息列表：[摘要块, ..., 最近消息...]
        """
        if not messages:
            return messages

        total_tokens = self._estimate_tokens(messages)
        # Token 太少，不需要压缩
        if total_tokens <= self.max_tokens:
            return messages

        # 0. 尝试预压缩记忆保存（要求 Agent 保存重要上下文）
        pre_save_result = {"saved": False, "summary": "no_agent"}
        if agent is not None:
            try:
                import asyncio
                try:
                    loop = asyncio.get_running_loop()
                    # 如果能获取到运行中的循环，说明我们在异步上下文中
                    # 使用 ThreadPoolExecutor 在新线程中运行
                    import concurrent.futures
                    with concurrent.futures.ThreadPoolExecutor() as executor:
                        future = executor.submit(
                            asyncio.run,
                            self.pre_compact_memory_save(messages, agent)
                        )
                        pre_save_result = future.result(timeout=60)
                except RuntimeError:
                    # 没有运行中的事件循环，可以直接用 asyncio.run()
                    pre_save_result = asyncio.run(
                        self.pre_compact_memory_save(messages, agent)
                    )
            except Exception as e:
                logger.warning(f"[MessageCompactor] pre_compact_memory_save failed: {e}")
                pre_save_result = {"saved": False, "summary": str(e)}

        logger.info(f"[MessageCompactor] pre_compact: saved={pre_save_result.get('saved')}, "
                    f"summary={str(pre_save_result.get('summary', ''))[:100]}")

        # 1. 分离 system 消息（始终保留在最前面）
        system_msgs = [m for m in messages if m.get("role") == "system"]
        history = [m for m in messages if m.get("role") != "system"]

        # 2. 保留最近消息
        recent = history[-self.max_recent:]
        older = history[:-self.max_recent]

        if not older:
            # 没有需要压缩的历史
            return messages

        # 3. 对更早的消息分组
        # 每组目标大小：让压缩后总条数 ≈ compression_ratio * 历史条数
        # 组数 = 压缩后目标条数，但至少 1 组
        target_compressed_count = max(1, int(len(older) * self.compression_ratio))
        num_groups = max(1, min(target_compressed_count, len(older) // 3))
        group_size = math.ceil(len(older) / num_groups)

        groups = []
        for i in range(0, len(older), group_size):
            groups.append(older[i:i + group_size])

        # 4. 对每组进行摘要（串行，await）
        summaries = []
        for group in groups:
            try:
                summary = self._summarize_group_sync(group)
                summaries.append(summary)
            except Exception as e:
                logger.warning(f"[MessageCompactor] 摘要失败: {e}，保留原始消息")
                # 摘要失败时保留原始消息
                for msg in group:
                    summaries.append(msg)

        # 5. 组装结果：system + 摘要块 + 最近消息
        result: list[dict] = []
        result.extend(system_msgs)

        # 添加压缩说明
        if older:
            result.append({
                "role": "system",
                "content": (
                    f"【上下文压缩】以下为 {len(groups)} 个历史会话段的摘要，"
                    f"原始 {len(older)} 条消息已压缩为 {len(summaries)} 条。"
                )
            })

        result.extend(summaries)
        result.extend(recent)

        return result

    def _summarize_group_sync(self, group: list[dict]) -> dict:
        """
        同步调用 LLM 对一组消息进行摘要。
        内部通过 asyncio.run 在同步上下文中运行异步代码。
        """
        import asyncio

        try:
            # Python 3.10+ 兼容：直接尝试获取运行中的事件循环
            try:
                loop = asyncio.get_running_loop()
                # 如果能获取到运行中的循环，说明我们在异步上下文中
                # 使用 ThreadPoolExecutor 在新线程中运行
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor() as executor:
                    future = executor.submit(
                        asyncio.run,
                        self._summarize_group_async(group)
                    )
                    return future.result(timeout=60)
            except RuntimeError:
                # 没有运行中的事件循环，可以直接用 asyncio.run()
                return asyncio.run(self._summarize_group_async(group))
        except Exception as e:
            logger.error(f"[MessageCompactor] LLM 摘要调用失败: {e}")
            raise

    async def _summarize_group_async(self, group: list[dict]) -> dict:
        """
        异步用 LLM 对一组消息进行摘要。
        """
        # 构建摘要提示
        prompt = self._build_summary_prompt(group)

        messages = [{"role": "user", "content": prompt}]
        summary_text = ""

        async for chunk in llm_service.chat(
            messages=messages,
            provider=self.summary_provider,
            model=self.summary_model,
            stream=False,  # 摘要不需要流式
            request_type="compact_summary"
        ):
            summary_text += chunk

        return {
            "role": "system",
            "content": f"【历史摘要】{summary_text.strip()}"
        }

    def _build_summary_prompt(self, group: list[dict]) -> str:
        """
        构建摘要提示词，引导 LLM 生成高质量摘要。
        """
        # 将消息格式化为文本
        lines = []
        for i, msg in enumerate(group):
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            # 截断过长的内容
            if len(content) > 800:
                content = content[:800] + "...[已截断]"
            timestamp = msg.get("timestamp", "")
            tool_name = msg.get("name", "")
            lines.append(f"[{i+1}] [{role}]" +
                        (f"[{timestamp}]" if timestamp else "") +
                        (f"[tool:{tool_name}]" if tool_name else "") +
                        f": {content}")

        conversation_text = "\n".join(lines)

        return f"""你是一个对话历史摘要助手。请对下面的会话片段进行压缩摘要。

## 要求
提取并保留以下关键信息：
1. **用户意图和目标**：用户想要完成什么
2. **已完成的工作**：哪些任务已成功完成
3. **关键工具调用结果**：重要工具的输出（如文件内容、搜索结果等）
4. **当前状态**：当前在做什么、有什么未解决的问题
5. **重要决策或结论**：对话中达成的关键结论

## 格式要求
- 使用中文
- 简洁有条理，每条信息不超过 2-3 句话
- 不要逐条重复原始消息，要提炼要点
- 如果某轮对话无重要信息可跳过
- 总字数控制在 300 字以内

## 会话片段
{conversation_text}

## 摘要
"""
