"""
Reflection Service — 会话记忆事实核查

在 Session Memory 提取后异步对 Agent 回复进行事实核查，
通过 web_search 验证事实性陈述，发现错误后记录到 pending_correction，
由 chat_service 在下一轮对话中注入修正提示。

主要入口：
- check_session_memory(): 全量事实核查（供 SessionMemoryService 调用）
- 也可由 end_conversation 工具触发
"""

import json
import logging
from typing import List, Dict

from services.reflection_tools import (
    REFLECTION_TOOL_SCHEMAS,
    execute_reflection_web_search,
)

logger = logging.getLogger(__name__)


class ReflectionService:
    """对话事实核查服务"""

    def __init__(self, agent_hash: str):
        self.agent_hash = agent_hash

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

    # ── 会话记忆事实核查（供 SessionMemoryService / end_conversation 调用）────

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
            "- **不要凭记忆判断**：即使你\u201c觉得\u201d某个答案不对，也必须搜索确认",
            "- **仅当搜索确认有误时才报告**：如果搜索结果与 Agent 回复一致，视为正确",
            "- 如果无法通过搜索获得明确结果，标记为\u201c无法确认\u201d，不报告为错误",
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
