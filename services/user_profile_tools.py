"""
User Profile 工具 — 仅供 User Profile SubAgent 使用

定义两个受限工具：
- user_profile_read: 读取当前 USER.md
- user_profile_write: 写入 /workspace/agent/USER.md（覆写模式）

这两个工具不注册到全局 TOOL_REGISTRY，仅在 user_profile_service 构造 LLM 请求时使用。
"""

from services.virtual_filesystem import VirtualFileSystem

USER_PROFILE_FILE_PATH = "/workspace/agent/USER.md"

# --- JSON Schema (OpenAI Function Calling) ---

USER_PROFILE_READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": "user_profile_read",
        "description": "读取当前 Agent 对用户的认知档案 /workspace/agent/USER.md。在更新画像前，使用此工具查看现有内容，以便决定如何合并/更新。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": []
        }
    }
}

USER_PROFILE_WRITE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "user_profile_write",
        "description": "将用户画像写入 /workspace/agent/USER.md。应为结构化的 Markdown 格式，与现有内容合并，避免重复，标注过时信息。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "要写入的完整 Markdown 格式用户画像内容"
                }
            },
            "required": ["content"]
        }
    }
}

# 提取器可用的工具 schema 列表
USER_PROFILE_TOOL_SCHEMAS = [USER_PROFILE_READ_SCHEMA, USER_PROFILE_WRITE_SCHEMA]


def execute_user_profile_read(agent_hash: str) -> str:
    """读取当前 USER.md"""
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    content = vfs.cat(USER_PROFILE_FILE_PATH)
    if content.startswith("Error: 文件不存在"):
        return "(空 — 暂无用户画像)"
    if content.startswith("Error:"):
        return content
    return content


MAX_USER_PROFILE_SIZE = 50 * 1024  # 50KB


def execute_user_profile_write(agent_hash: str, content: str) -> str:
    """写入 USER.md（覆写模式）"""
    if not content or not content.strip():
        return "Error: 内容不能为空"
    content_bytes = content.encode("utf-8")
    if len(content_bytes) > MAX_USER_PROFILE_SIZE:
        return f"Error: 内容过大 ({len(content_bytes)} bytes)，上限为 {MAX_USER_PROFILE_SIZE} bytes"
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    return vfs.echo(content, USER_PROFILE_FILE_PATH, append=False)
