"""
Session Memory 工具 — 仅供 Session Memory SubAgent 使用

定义三个受限工具：
- session_memory_read: 读取当前 session_memory.md
- session_memory_write: 写入 /workspace/agent/session_memory.md
- session_memory_file_list: 列出 /workspace/agent/ 下的文件（用于检查已存在的技能）

这些工具不注册到全局 TOOL_REGISTRY，仅在 session_memory_service 构造 LLM 请求时使用。
"""

from services.virtual_filesystem import VirtualFileSystem

SESSION_MEMORY_FILE_PATH = "/workspace/agent/session_memory.md"

# --- JSON Schema (OpenAI Function Calling) ---

SESSION_MEMORY_READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": "session_memory_read",
        "description": "读取当前会话记忆文件 /workspace/agent/session_memory.md。在更新记忆前，使用此工具查看现有笔记内容，以便决定如何合并/更新。",
        "parameters": {
            "type": "object",
            "properties": {},
            "required": []
        }
    }
}

SESSION_MEMORY_WRITE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "session_memory_write",
        "description": "将会话记忆写入 /workspace/agent/session_memory.md。应为结构化的 Markdown 格式，与现有笔记合并，避免重复，删除过时信息。",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "要写入的完整 Markdown 格式会话记忆内容"
                }
            },
            "required": ["content"]
        }
    }
}

SESSION_MEMORY_FILE_LIST_SCHEMA = {
    "type": "function",
    "function": {
        "name": "session_memory_file_list",
        "description": "列出 /workspace/agent/ 下的文件目录，用于检查已存在的技能文件。创建新技能前应先列出目录确认是否已存在同名技能。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "要列出的目录路径，如 /workspace/agent/skills/"
                }
            },
            "required": ["path"]
        }
    }
}

# 提取器可用的工具 schema 列表
SESSION_MEMORY_TOOL_SCHEMAS = [
    SESSION_MEMORY_READ_SCHEMA,
    SESSION_MEMORY_WRITE_SCHEMA,
    SESSION_MEMORY_FILE_LIST_SCHEMA,
]


def execute_session_memory_read(agent_hash: str) -> str:
    """读取当前 session_memory.md"""
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    content = vfs.cat(SESSION_MEMORY_FILE_PATH)
    if content.startswith("Error: 文件不存在"):
        return "(空 — 暂无会话记忆)"
    if content.startswith("Error:"):
        return content
    return content


def execute_session_memory_file_list(agent_hash: str, path: str) -> str:
    """列出 agent workspace 下的文件"""
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    try:
        items = vfs.ls(path)
        if not items:
            return "(空目录)"
        return "\n".join(items)
    except Exception as e:
        return f"Error: 列出目录失败: {e}"


MAX_SESSION_MEMORY_SIZE = 50 * 1024  # 50KB


def execute_session_memory_write(agent_hash: str, content: str) -> str:
    """写入 session_memory.md（覆写模式）"""
    if not content or not content.strip():
        return "Error: 内容不能为空"
    content_bytes = content.encode("utf-8")
    if len(content_bytes) > MAX_SESSION_MEMORY_SIZE:
        return f"Error: 内容过大 ({len(content_bytes)} bytes)，上限为 {MAX_SESSION_MEMORY_SIZE} bytes"
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    return vfs.echo(content, SESSION_MEMORY_FILE_PATH, append=False)
