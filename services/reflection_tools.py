"""
Reflection 工具 — 仅供 Reflection SubAgent 使用

定义两个受限工具：
- reflection_web_search: 公有搜索（防止搜索私有知识库造成循环污染）
- reflection_write: 写入 /workspace/agent/reflection.md（覆写模式）

这两个工具不注册到全局 TOOL_REGISTRY，仅在 reflection_service 构造 LLM 请求时使用。
"""

from services.virtual_filesystem import VirtualFileSystem

REFLECTION_FILE_PATH = "/workspace/agent/reflection.md"

# --- JSON Schema (OpenAI Function Calling) ---

REFLECTION_WEB_SEARCH_SCHEMA = {
    "type": "function",
    "function": {
        "name": "reflection_web_search",
        "description": (
            "公有网络搜索，用于事实核查。搜索互联网获取最新信息以验证对话中的事实性陈述。"
            "每次搜索一个查询，优先使用简短的中文关键词。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索查询，用中文关键词"
                }
            },
            "required": ["query"]
        }
    }
}

REFLECTION_WRITE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "reflection_write",
        "description": (
            "将事实核查报告写入 /workspace/agent/reflection.md。"
            "应为结构化 Markdown 格式，第一行必须包含 consumed: false。"
            "搜索多轮后最终调用一次此工具。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "要写入的完整 Markdown 格式核查报告内容，第一行必须为 consumed: false"
                }
            },
            "required": ["content"]
        }
    }
}

# 提取器可用的工具 schema 列表
REFLECTION_TOOL_SCHEMAS = [REFLECTION_WEB_SEARCH_SCHEMA, REFLECTION_WRITE_SCHEMA]


async def execute_reflection_web_search(query: str) -> str:
    """公有搜索（使用 Qwen 搜索，防止循环污染）"""
    from services.search_service import SearchService
    return await SearchService().search_qwen(query)


def execute_reflection_write(agent_hash: str, content: str) -> str:
    """写入 reflection.md（覆写模式）"""
    if not content or not content.strip():
        return "Error: 内容不能为空"
    content_bytes = content.encode("utf-8")
    if len(content_bytes) > 50 * 1024:  # 50KB 上限
        return f"Error: 内容过大 ({len(content_bytes)} bytes)，上限为 50KB"
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    return vfs.echo(content, REFLECTION_FILE_PATH, append=False)
