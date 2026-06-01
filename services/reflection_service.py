"""
Reflection Service — 对话事实核查后台提取器

在每轮对话后异步对 Agent 回复进行事实核查，标记错误和存疑信息，
防止错误信息被摘要提取后进入向量搜索，造成历史污染。

参考 UserProfileService 架构：
- 阈值判断：独立计数器，增量 >= 10 条或 end_conversation 时触发
- 提取执行：用受限工具集调用 LLM，搜索验证后写入 reflection.md
- 非阻塞：通过 asyncio.create_task 在后台运行，不影响主对话流
"""

import asyncio
import json
import logging
import re
import time
from typing import List, Dict, Optional, Any

from config import settings
from services.reflection_tools import (
    REFLECTION_TOOL_SCHEMAS,
    REFLECTION_FILE_PATH,
    execute_reflection_web_search,
    execute_reflection_write,
)

logger = logging.getLogger(__name__)


# ── 配置 ──────────────────────────────────────────────────

class ReflectionConfig:
    MIN_MESSAGES_BETWEEN_REFLECTIONS = 10  # 新增 10 条消息后才触发下一轮
    TRIGGER_ON_END_CONVERSATION = True     # end_conversation 时也跑
    MODEL = "deepseek-v4-flash"            # 与主模型相同
    ENABLE_THINKING = True                 # 开启深度思考，测试证实效果更好且不增加延迟
    EXTRACTION_TIMEOUT = 90                # 最长 90 秒，含搜索和推理
    SEARCH_MODE = "balanced"               # 只使用公有搜索，防止污染


# ── 提取提示词 ────────────────────────────────────────────

EXTRACTION_SYSTEM_PROMPT = """你是 FeClaw 教学「事实核查员」。你的任务是对一轮师生对话进行批判性审查。

## 你的角色
你不是在参与对话，而是在**事后审视**对话记录。找出所有**可能错误或有疑问**的事实性陈述，用 web_search 工具验证。

## 工作流程
1. **扫描**：标记所有事实性陈述（数字、数据、定义、日期、地点、人名）
2. **验证**：逐个通过 web_search 搜索求证，先搜再下结论
3. **评估**：每个结论标注 ✅正确/❌错误/⚠️存疑/➖无法验证 + 置信度
4. **报告**：结构化输出核查报告，包含搜索证据摘要

## 规则
- 每个结论要注明搜索证据摘要
- 如果搜索无结果，标注"搜索无结果"而非强行下结论
- 最后给出整体可靠性评分（百分比）和风险等级（安全/低/中/高）
- 只调用公有搜索（web_search 工具），不要使用任何私有知识库

## 输出格式
核查完成后调用 reflection_write 工具写入报告。报告格式：

```
consumed: false
# 事实核查报告

## 状态
generated_at: {当前时间}

## 发现的问题
1. ❌ [严重] 简短标题
   - 原文：引述对话中的具体陈述
   - 事实：搜索验证后的真实情况
   - 证据：搜索证据摘要
   - 置信度：高/中/低

2. ⚠️ [存疑] 简短标题
   ...
```

如果没有发现任何事实错误，也请写入一份报告说明对话事实可靠，格式同上但「发现的问题」写"无"。"""


# ── Service ───────────────────────────────────────────────

class ReflectionService:
    """对话事实核查服务 — 轻量级 SubAgent"""

    def __init__(self, agent_hash: str):
        self.agent_hash = agent_hash

    # ── 读写 ──────────────────────────────────────────────

    def get_report(self) -> Optional[str]:
        """读取当前 reflection.md 内容"""
        from services.virtual_filesystem import VirtualFileSystem
        content = VirtualFileSystem(agent_hash=self.agent_hash).cat(REFLECTION_FILE_PATH)
        if content and not content.startswith("Error"):
            return content
        return None

    def save_report(self, content: str) -> str:
        """写入 reflection.md（覆写模式）"""
        return execute_reflection_write(self.agent_hash, content)

    # ── 消费状态 ──────────────────────────────────────────

    @staticmethod
    def _parse_consumed(report_text: str) -> bool:
        """从 report 内容中解析 consumed 状态"""
        if not report_text:
            return True  # 无 report 视为已消费
        first_line = report_text.split('\n')[0].strip()
        return first_line == "consumed: true"

    @staticmethod
    def _mark_consumed_flag(report_text: str) -> str:
        """将 consumed 标记改为 true"""
        if not report_text:
            return report_text
        lines = report_text.split('\n')
        if lines and lines[0].strip() in ("consumed: false", "consumed: true"):
            lines[0] = "consumed: true"
            return '\n'.join(lines)
        return "consumed: true\n" + report_text

    def mark_consumed(self) -> None:
        """标记 reflection.md 为已消费"""
        report = self.get_report()
        if not report:
            return
        updated = self._mark_consumed_flag(report)
        self.save_report(updated)
        logger.info("[Reflection] Marked report as consumed for agent %s", self.agent_hash)

    def has_unconsumed_errors(self) -> bool:
        """检查 reflection.md 是否有未消费的错误（❌ 标记）

        Returns True only if:
        - reflection.md 存在
        - consumed 标记为 false
        - 包含 ❌ 错误标记
        """
        report = self.get_report()
        if not report:
            return False
        if self._parse_consumed(report):
            return False
        return "❌" in report

    # ── 注入信息提取 ──────────────────────────────────────

    def build_correction_injection(self) -> Optional[str]:
        """从 reflection.md 提取错误信息，构建【信息更正】注入文本

        只提取 ❌ 错误（不提取 ⚠️ 存疑），返回结构化更正段落。
        读取后调用 mark_consumed() 标记已消费。
        """
        report = self.get_report()
        if not report:
            return None
        if self._parse_consumed(report):
            return None

        # 检查是否有 ❌ 错误
        if "❌" not in report:
            return None

        # 提取所有 ❌ 条目
        correction_items = self._extract_error_items(report)
        if not correction_items:
            return None

        # 标记已消费
        self.mark_consumed()
        logger.info("[Reflection] Injected corrections for agent %s: %d error(s)", self.agent_hash, len(correction_items))

        items_text = "\n".join(f"  - {item}" for item in correction_items)
        return (
            "\n\n【⚠️ 上轮信息更正】\n"
            "以下内容已被事实核查确认有误，请在本轮回复中适时纠正：\n"
            f"{items_text}\n"
            "请自然地纠正这些错误（如「对了，我核实了一下，之前说的…有误，实际是…」），"
            "不要提及「核查」或「Reflection」等内部机制。"
        )

    @staticmethod
    def _extract_error_items(report: str) -> List[str]:
        """从 reflection.md 中提取 ❌ 错误的摘要行"""
        items = []
        lines = report.split('\n')
        for line in lines:
            stripped = line.strip()
            # 匹配形如 "1. ❌ [严重] ..." 或 "- ❌ ..."
            if '❌' in stripped:
                # 清理序号和标签，提取核心信息
                cleaned = re.sub(r'^\d+\.\s*❌\s*(\[.*?\]\s*)?', '', stripped)
                cleaned = re.sub(r'^[-*]\s*❌\s*(\[.*?\]\s*)?', '', cleaned)
                if cleaned and len(cleaned) > 5:
                    items.append(cleaned)
        return items

    # ── 阈值判断 ──────────────────────────────────────────

    @staticmethod
    def trigger_if_needed(
        messages: List[Dict],
        last_reflect_msg_index: int = 0,
        last_assistant_message: str = "",
        is_running: bool = False,
    ) -> Dict[str, Any]:
        """
        判断是否应触发事实核查。

        Returns:
            {
                "should_trigger": bool,
                "reason": str,
            }
        """
        # 如果上一轮仍在运行中，跳过（防积压）
        if is_running:
            return {"should_trigger": False, "reason": "上一轮 Reflection 仍在运行中"}

        current_msg_count = len(messages)
        new_msg_count = current_msg_count - last_reflect_msg_index

        # 1. 检查 end_conversation 触发
        if ReflectionConfig.TRIGGER_ON_END_CONVERSATION and last_assistant_message:
            end_keywords = [
                "end_conversation", "结束对话", "对话结束", "会话结束",
                "本次对话已结束", "对话已保存", "感谢使用",
            ]
            msg_lower = last_assistant_message.lower()
            for kw in end_keywords:
                if kw.lower() in msg_lower:
                    return {
                        "should_trigger": True,
                        "reason": f"end_conversation 触发：检测到结束对话关键词 '{kw}'",
                    }

        # 2. 检查增量阈值
        if new_msg_count >= ReflectionConfig.MIN_MESSAGES_BETWEEN_REFLECTIONS:
            return {
                "should_trigger": True,
                "reason": f"增量触发：新消息 {new_msg_count} >= {ReflectionConfig.MIN_MESSAGES_BETWEEN_REFLECTIONS}",
            }

        return {
            "should_trigger": False,
            "reason": f"增量不足：新消息 {new_msg_count} < {ReflectionConfig.MIN_MESSAGES_BETWEEN_REFLECTIONS}",
        }

    # ── 提取执行 ──────────────────────────────────────────

    async def extract(self, messages: List[Dict]) -> bool:
        """
        执行事实核查提取。

        Args:
            messages: 对话消息列表 [{"role": ..., "content": ...}, ...]

        Returns:
            True if extraction succeeded (report written), False otherwise
        """
        t0 = time.time()

        try:
            async with asyncio.timeout(ReflectionConfig.EXTRACTION_TIMEOUT):
                return await self._extract_impl(messages, t0)
        except asyncio.TimeoutError:
            elapsed = time.time() - t0
            logger.error("[Reflection] Extraction timeout after %.1fs for agent %s", elapsed, self.agent_hash)
            return False
        except Exception as e:
            elapsed = time.time() - t0
            logger.error("[Reflection] Extraction failed in %.1fs for agent %s: %s", elapsed, self.agent_hash, e, exc_info=True)
            return False

    async def _extract_impl(self, messages: List[Dict], t0: float) -> bool:
        """extract 的实际实现（在 timeout 上下文中运行）"""
        from services.llm_service import llm_service

        # 1. 构建对话文本
        conversation_text = self._format_conversation(messages)

        # 2. 构建完整消息
        extraction_messages = [
            {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
            {"role": "user", "content": f"请审查以下对话，找出所有事实性错误。对每个存疑陈述使用 web_search 查证。\n\n--- 对话记录开始 ---\n{conversation_text}\n--- 对话记录结束 ---\n\n给出结构化的核查报告。"},
        ]

        # 3. 调用 LLM（带受限工具集），最多 8 轮
        max_rounds = 8
        for round_num in range(max_rounds):
            response = await llm_service.chat_with_tools(
                messages=extraction_messages,
                tools=REFLECTION_TOOL_SCHEMAS,
                provider="deepseek",
                model=ReflectionConfig.MODEL,
                request_type="reflection",
            )

            tool_calls = response.get("tool_calls")
            content = response.get("content", "")

            if not tool_calls:
                # 无工具调用 → LLM 认为无需更新或已完成
                logger.info(
                    "[Reflection] LLM returned no tool_calls in round %d for agent %s, content preview: %s",
                    round_num, self.agent_hash, content[:200]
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

                if func_name == "reflection_web_search":
                    query = args.get("query", "")
                    result = await execute_reflection_web_search(query)
                    logger.info("[Reflection] Web search '%s' → %d chars", query[:60], len(result))
                elif func_name == "reflection_write":
                    report_content = args.get("content", "")
                    result = execute_reflection_write(self.agent_hash, report_content)
                    logger.info(
                        "[Reflection] Write result for agent %s: %s",
                        self.agent_hash, result[:100]
                    )
                else:
                    result = f"Error: 未知工具 {func_name}"

                tool_results.append((tc, func_name, result))

            # 统一添加 assistant 消息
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

                if func_name == "reflection_write":
                    elapsed = time.time() - t0
                    logger.info(
                        "[Reflection] Extraction complete in %.1fs for agent %s (rounds=%d)",
                        elapsed, self.agent_hash, round_num + 1
                    )
                    return True

        elapsed = time.time() - t0
        logger.info("[Reflection] Extraction finished in %.1fs for agent %s (no write performed)", elapsed, self.agent_hash)
        return False

    @staticmethod
    def _format_conversation(messages: List[Dict]) -> str:
        """将消息列表格式化为可读对话文本"""
        lines = []
        for msg in messages:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            if not isinstance(content, str):
                if isinstance(content, list):
                    text_parts = [
                        item.get("text", "") for item in content
                        if isinstance(item, dict) and item.get("type") == "text"
                    ]
                    content = " ".join(text_parts)
                else:
                    content = str(content)

            if role == "user":
                lines.append(f"学生: {content}")
            elif role == "assistant":
                if len(content) > 1000:
                    content = content[:1000] + "...(截断)"
                lines.append(f"AI: {content}")
            elif role == "tool":
                preview = content[:200] + "..." if len(content) > 200 else content
                lines.append(f"[工具结果]: {preview}")
            else:
                lines.append(f"[{role}]: {content}")
        return "\n\n".join(lines)

    # ── 会话记忆事实核查（供 SessionMemoryService 调用）────

    async def check_session_memory(
        self,
        messages: list,
        previous_correction: str = None,
    ) -> dict:
        """
        全量会话记忆事实核查（带 web search 验证）。

        通过 chat_with_tools 让 LLM 在报告错误前先用 web_search 核实，
        最大限度降低幻觉。

        Args:
            messages: 全量对话消息（1-N）
            previous_correction: 上一轮修正提示文本（如果有）

        Returns:
            {has_errors, short_desc, topic, detail, checked_clean}
        """
        from services.llm_service import llm_service

        conversation_text = self._format_conversation(messages)
        prompt = self._build_search_prompt(conversation_text, previous_correction)

        try:
            llm_messages = [{"role": "system", "content": prompt}]

            # 最多 4 轮工具调用（搜索 + 最终输出）
            max_rounds = 4
            for round_num in range(max_rounds):
                response = await llm_service.chat_with_tools(
                    messages=llm_messages,
                    tools=REFLECTION_TOOL_SCHEMAS,
                    request_type="reflection_check",
                )

                tool_calls = response.get("tool_calls")
                content = response.get("content", "")

                if not tool_calls:
                    # LLM 已完成核查，解析 JSON 结果
                    result = self._parse_json_response(content)
                    return self._normalize_check_result(result)
                
                # 执行工具调用
                tool_results = []
                for tc in tool_calls:
                    func_name = tc.get("function", {}).get("name", "")
                    args_str = tc.get("function", {}).get("arguments", "{}")
                    try:
                        args = json.loads(args_str)
                    except json.JSONDecodeError:
                        args = {}
                    
                    if func_name == "reflection_web_search":
                        query = args.get("query", "")
                        result_str = await execute_reflection_web_search(query)
                        tool_results.append((tc, func_name, f"## 搜索结果：{query}\n{result_str[:3000]}"))
                    else:
                        tool_results.append((tc, func_name, f"未知工具: {func_name}"))
                
                # 把工具结果追加到消息
                for tc, func_name, result_str in tool_results:
                    llm_messages.extend([
                        {"role": "assistant", "content": None, "tool_calls": [tc]},
                        {"role": "tool", "tool_call_id": tc.get("id", ""), "content": result_str},
                    ])

            # 超过最大轮次，用最后一条文本内容
            return self._normalize_check_result({"has_errors": False})

        except Exception as e:
            logger.error("[Reflection] check_session_memory failed: %s", e, exc_info=True)
            return {"has_errors": False, "short_desc": "", "topic": "", "detail": "", "checked_clean": []}

    def _build_search_prompt(self, conversation_text: str, previous_correction: str = None) -> str:
        """构建带 web search 的事实核查提示词"""
        prompt_parts = [
            "你是一名严格的事实核查员。你的任务是对以下对话中 Agent 的回复进行事实核查。",
            f"你可以使用 `reflection_web_search` 工具在网络上搜索来验证任何存疑的事实陈述。",
            "",
            "## 重要规则",
            "- **必须搜索核实**：对于任何事实性陈述（日期、时间、地点、数字、公式、事件等），先用 web_search 搜索验证，再下结论",
            "- **不要凭记忆判断**：即使你"觉得"某个答案不对，也必须搜索确认",
            "- **仅当搜索确认有误时才报告**：如果搜索结果与 Agent 回复一致，视为正确",
            "- 如果无法通过搜索获得明确结果，标记为"无法确认"，不报告为错误",
            "",
            "## 本轮对话内容",
            conversation_text,
        ]

        if previous_correction:
            prompt_parts.extend([
                "",
                "## 前一轮修正提示",
                f'系统之前给出过以下修正提示："{previous_correction}"',
                "请确认：",
                "a) 本轮对话中用户是否再次讨论了这个 topic？",
                "b) 如果是，Agent 这次的回复是否已经修正了该问题？",
                "c) 如果 Agent 仍然犯了同样的错误，请重新报告",
                "d) 如果 Agent 已正确回答或本轮未涉及，则忽略",
            ])

        prompt_parts.extend([
            "",
            "## 核查流程",
            "1. 逐条阅读对话消息，提取 Agent 回复中的事实性陈述",
            "2. 对每一个存疑的陈述，调用 reflection_web_search 搜索验证",
            "3. 收集搜索结果后，综合分析",
            "4. 输出最终核查报告",
            "",
            "## 输出格式（最后一条回复必须是纯 JSON）",
            "只需要输出 JSON，不要有任何其他文本：",
            "{",
            '    "has_errors": true,',
            '    "short_desc": "一针见血的简短描述，不超过50字",',
            '    "topic": "话题标签，如圆周运动",',
            '    "detail": "详细修正建议，包含搜索验证说明",',
            '    "checked_clean": []',
            "}",
            "",
            "如果没有发现任何事实错误：",
            "{",
            '    "has_errors": false,',
            '    "short_desc": "",',
            '    "topic": "",',
            '    "detail": "",',
            '    "checked_clean": []',
            "}",
        ])

        return "\n".join(prompt_parts)

    @staticmethod
    def _parse_json_response(text: str) -> dict:
        """从 LLM 回复中提取 JSON"""
        import re
        # 尝试整体解析
        text = text.strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        
        # 尝试用代码块提取
        m = re.search(r'```(?:json)?\s*({.*?})\s*```', text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(1))
            except json.JSONDecodeError:
                pass
        
        # 尝试平衡花括号
        brace_start = text.find('{')
        if brace_start >= 0:
            depth = 0
            for i in range(brace_start, len(text)):
                if text[i] == '{': depth += 1
                elif text[i] == '}': depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[brace_start:i+1])
                    except json.JSONDecodeError:
                        break
        
        return {}

    @staticmethod
    def _normalize_check_result(result: dict) -> dict:
        """规范化核查结果，确保字段完整"""
        return {
            "has_errors": bool(result.get("has_errors", False)),
            "short_desc": str(result.get("short_desc", ""))[:100],
            "topic": str(result.get("topic", "")),
            "detail": str(result.get("detail", "")),
            "checked_clean": result.get("checked_clean", [])
            if isinstance(result.get("checked_clean"), list)
            else [],
        }
