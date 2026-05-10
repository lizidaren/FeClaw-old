"""
LLM服务封装
支持智谱AI等大模型提供商
"""

import json
import logging
import httpx
from abc import ABC, abstractmethod
from typing import AsyncGenerator, Optional, Dict, Any, List
from config import settings
from models.database import LLMStat, SessionLocal

import asyncio

logger = logging.getLogger(__name__)



def _extract_balanced_json(text: str) -> Optional[str]:
    """
    从文本中提取 JSON 对象（使用平衡花括号算法）。
    忽略 LaTeX 公式中的嵌套花括号。
    """
    start = text.find("{")
    if start == -1:
        return None

    depth = 0
    i = start
    in_latex = False
    latex_commands = {
        "frac", "sqrt", "binom", "left", "right", "mathbf", "mathit", "mathrm",
        "text", "mathbb", "hat", "vec", "dot", "bar", "underline", "overline",
        "overbrace", "underbrace", "overset", "underset", "substack", "begin", "end",
        "sum", "int", "lim", "min", "max", "sin", "cos", "tan", "log", "ln"
    }

    while i < len(text):
        ch = text[i]

        # 检测 LaTeX 命令
        if ch == "\\" and i + 1 < len(text):
            rest = text[i+1:].lstrip()
            cmd_match = __import__("re").match(r"([a-zA-Z]+)", rest)
            if cmd_match:
                cmd = cmd_match.group(1)
                if cmd in latex_commands:
                    in_latex = True
                    i += 1 + cmd_match.end()
                    continue

        if in_latex:
            if ch == "}":
                # 可能是 LaTeX 参数闭合
                if i + 1 < len(text) and text[i+1] in ("{", " ", ",", ")", "$", "\n"):
                    in_latex = False
            if ch == " " or ch == "\n":
                in_latex = False
            i += 1
            continue

        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i+1]
        i += 1
    return None


class LLMProvider(ABC):
    """LLM提供商抽象基类"""

    @abstractmethod
    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None
    ) -> AsyncGenerator[str, None]:
        pass


class DeepSeekProvider(LLMProvider):
    """DeepSeek提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://api.deepseek.com"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False
    ) -> AsyncGenerator[str, None]:
        """调用DeepSeek API"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or "deepseek-chat",
            "messages": messages,
            "stream": stream,
        }

        if response_format:
            payload["response_format"] = response_format

        if max_tokens:
            payload["max_tokens"] = max_tokens

        # DeepSeek 的深度思考参数
        if reasoning_effort:
            payload["thinking"] = {"type": "enabled"}

        async with httpx.AsyncClient(timeout=120.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                content = parsed.get("choices", [{}])[0].get("delta", {}).get("content", "")
                                if content:
                                    yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class DoubaoProvider(LLMProvider):
    """豆包提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://ark.cn-beijing.volces.com/api/v3"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
    ) -> AsyncGenerator[str, None]:
        """调用豆包API"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or "doubao-seed-2-0-lite-260215",
            "messages": messages,
            "stream": stream,
        }

        if response_format:
            payload["response_format"] = response_format

        if max_tokens:
            payload["max_tokens"] = max_tokens

        # 豆包的深度思考参数 reasoning_effort
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort

        async with httpx.AsyncClient(timeout=120.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                # 豆包的推理过程在 reasoning_content 字段中
                                reasoning_content = parsed.get("choices", [{}])[0].get("delta", {}).get("reasoning_content", "")
                                content = parsed.get("choices", [{}])[0].get("delta", {}).get("content", "")
                                # 优先输出推理过程，然后再输出内容
                                if reasoning_content:
                                    yield reasoning_content
                                if content:
                                    yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class ZhipuAIProvider(LLMProvider):
    """智谱AI提供商"""

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://open.bigmodel.cn/api/paas/v4"

    async def chat(
        self,
        messages: List[Dict[str, str]],
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False
    ) -> AsyncGenerator[str, None]:
        """调用智谱AI API"""

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": model or settings.DEFAULT_LLM_MODEL,
            "messages": messages,
            "stream": stream,
        }

        if max_tokens:
            payload["max_tokens"] = max_tokens

        if response_format:
            payload["response_format"] = response_format

        # 智谱AI的深度思考参数（仅对支持 thinking 的模型如 glm-4.6v 生效）
        if disable_thinking and model and "glm-4.6v" in model:
            payload["thinking"] = {"type": "disabled"}
        elif reasoning_effort:
            # 智谱AI使用 thinking 参数，格式为 {"type": "enabled"}
            payload["thinking"] = {"type": "enabled"}

        async with httpx.AsyncClient(timeout=120.0) as client:
            if stream:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                ) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            data = line[6:]
                            if data == "[DONE]":
                                break
                            try:
                                parsed = json.loads(data)
                                content = parsed.get("choices", [{}])[0].get("delta", {}).get("content", "")
                                if content:
                                    yield content
                            except json.JSONDecodeError:
                                continue
            else:
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload
                )
                response.raise_for_status()
                result = response.json()
                content = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                yield content


class LLMService:
    """LLM服务管理器"""
    
    def __init__(self):
        self.providers: Dict[str, LLMProvider] = {}

        # 初始化提供商
        if settings.ZHIPU_API_KEY:
            self.providers["zhipuai"] = ZhipuAIProvider(settings.ZHIPU_API_KEY)
        if settings.DEEPSEEK_API_KEY:
            self.providers["deepseek"] = DeepSeekProvider(settings.DEEPSEEK_API_KEY)
        if settings.DOUBAO_API_KEY:
            self.providers["doubao"] = DoubaoProvider(settings.DOUBAO_API_KEY)
    
    def get_provider(self, provider_name: str) -> LLMProvider:
        """获取提供商"""
        provider = self.providers.get(provider_name)
        if not provider:
            raise ValueError(f"Unknown LLM provider: {provider_name}")
        return provider
    
    async def chat(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        stream: bool = True,
        response_format: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
        disable_thinking: bool = False,
        request_type: str = "chat"
    ) -> AsyncGenerator[str, None]:
        """调用LLM聊天"""

        provider_name = provider or settings.DEFAULT_LLM_PROVIDER
        p = self.get_provider(provider_name)

        # 记录统计（异步，不阻塞主流程）
        asyncio.create_task(self._record_stat(provider_name, model or settings.DEFAULT_LLM_MODEL, request_type))

        async for chunk in p.chat(
            messages=messages,
            stream=stream,
            response_format=response_format,
            model=model,
            reasoning_effort=reasoning_effort,
            max_tokens=max_tokens,
            disable_thinking=disable_thinking
        ):
            yield chunk
    
    async def chat_json(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        request_type: str = "chat"
    ) -> Dict[str, Any]:
        """调用LLM并解析JSON响应"""
        
        full_response = ""
        async for chunk in self.chat(
            messages=messages,
            provider=provider,
            model=model,
            stream=False,
            response_format={"type": "json_object"},
            request_type=request_type
        ):
            full_response += chunk

        # 清理 markdown 代码块标记
        import re
        cleaned = re.sub(r"^```(?:json)?\s*", "", full_response, flags=re.MULTILINE)
        cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.MULTILINE)

        try:
            return json.loads(cleaned.strip())
        except json.JSONDecodeError:
            # 尝试用平衡花括号算法提取 JSON
            json_candidate = _extract_balanced_json(cleaned)
            if json_candidate:
                return json.loads(json_candidate)
            # 最后尝试：直接strip后解析
            cleaned = full_response.strip()
            return json.loads(cleaned)
    
    async def chat_with_tools(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        request_type: str = "agent_tool"
    ) -> Dict[str, Any]:
        """调用LLM支持工具调用（function calling），返回包含tool_calls的响应（非流式）"""
        
        provider_name = provider or "deepseek"
        api_key = None
        base_url = None
        
        # 获取 provider 的 API key 和 base URL
        if provider_name == "deepseek":
            api_key = settings.DEEPSEEK_API_KEY
            base_url = "https://api.deepseek.com"
        elif provider_name == "zhipuai":
            api_key = settings.ZHIPU_API_KEY
            base_url = "https://open.bigmodel.cn/api/paas/v4"
        elif provider_name == "doubao":
            api_key = settings.DOUBAO_API_KEY
            base_url = "https://ark.cn-beijing.volces.com/api/v3"
        else:
            raise ValueError(f"Unknown provider for tools: {provider_name}")
        
        if not api_key:
            raise ValueError(f"API key not configured for provider: {provider_name}")
        
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        
        payload = {
            "model": model or "deepseek-chat",
            "messages": messages,
            "stream": False,
        }
        
        if tools:
            payload["tools"] = tools
        
        # 记录统计
        asyncio.create_task(self._record_stat(provider_name, model or "deepseek-chat", request_type))
        
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload
            )
            response.raise_for_status()
            result = response.json()
            
            message = result.get("choices", [{}])[0].get("message", {})
            content = message.get("content", "") or ""
            tool_calls = message.get("tool_calls", None)
            
            return {
                "content": content,
                "tool_calls": tool_calls
            }
    
    async def chat_with_tools_stream(
        self,
        messages: List[Dict[str, str]],
        provider: Optional[str] = None,
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        request_type: str = "agent_tool_stream"
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """
        流式调用LLM支持工具调用
        
        Yields:
            {"type": "token", "content": "..."} - 文本片段
            {"type": "done", "content": "...", "tool_calls": [...]} - 流结束，包含完整信息
        """
        
        provider_name = provider or "deepseek"
        api_key = None
        base_url = None
        
        # 获取 provider 的 API key 和 base URL
        if provider_name == "deepseek":
            api_key = settings.DEEPSEEK_API_KEY
            base_url = "https://api.deepseek.com"
        elif provider_name == "zhipuai":
            api_key = settings.ZHIPU_API_KEY
            base_url = "https://open.bigmodel.cn/api/paas/v4"
        elif provider_name == "doubao":
            api_key = settings.DOUBAO_API_KEY
            base_url = "https://ark.cn-beijing.volces.com/api/v3"
        else:
            raise ValueError(f"Unknown provider for tools: {provider_name}")
        
        if not api_key:
            raise ValueError(f"API key not configured for provider: {provider_name}")
        
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }
        
        payload = {
            "model": model or "deepseek-chat",
            "messages": messages,
            "stream": True,  # 流式模式
        }
        
        if tools:
            payload["tools"] = tools
        
        # 记录统计
        asyncio.create_task(self._record_stat(provider_name, model or "deepseek-chat", request_type))
        
        full_content = ""
        tool_calls_data = None
        
        async with httpx.AsyncClient(timeout=120.0) as client:
            async with client.stream(
                "POST",
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload
            ) as response:
                response.raise_for_status()
                
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    
                    data = line[6:]
                    if data == "[DONE]":
                        break
                    
                    try:
                        parsed = json.loads(data)
                        choice = parsed.get("choices", [{}])[0]
                        
                        # 处理增量内容
                        delta = choice.get("delta", {})
                        content_chunk = delta.get("content", "")
                        
                        if content_chunk:
                            full_content += content_chunk
                            yield {"type": "token", "content": content_chunk}
                        
                        # 处理 tool_calls（在流的最后部分）
                        delta_tool_calls = delta.get("tool_calls", None)
                        if delta_tool_calls:
                            # 累积 tool_calls 信息
                            if tool_calls_data is None:
                                tool_calls_data = []
                            
                            for tc in delta_tool_calls:
                                idx = tc.get("index", 0)
                                # 找到或创建对应的 tool_call
                                while len(tool_calls_data) <= idx:
                                    tool_calls_data.append({
                                        "id": "",
                                        "type": "function",
                                        "function": {"name": "", "arguments": ""}
                                    })
                                
                                # 更新信息
                                if tc.get("id"):
                                    tool_calls_data[idx]["id"] = tc["id"]
                                if tc.get("function", {}).get("name"):
                                    tool_calls_data[idx]["function"]["name"] = tc["function"]["name"]
                                if tc.get("function", {}).get("arguments"):
                                    tool_calls_data[idx]["function"]["arguments"] += tc["function"]["arguments"]
                        
                    except json.JSONDecodeError:
                        continue
        
        # 流结束，返回完整信息
        yield {
            "type": "done",
            "content": full_content,
            "tool_calls": tool_calls_data
        }
    
    async def _record_stat(self, provider: str, model: str, request_type: str):
        """记录LLM调用统计"""
        try:
            db = SessionLocal()
            stat = LLMStat(
                provider=provider,
                model=model,
                request_type=request_type
            )
            db.add(stat)
            db.commit()
            db.close()
        except Exception as e:
            logger.error(f"Failed to record LLM stat: {e}")


# 全局LLM服务实例
llm_service = LLMService()