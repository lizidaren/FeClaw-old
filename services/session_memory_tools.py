"""
Session Memory 工具 — 仅供 Session Memory SubAgent 使用

定义四个通用工具（不注册全局 TOOL_REGISTRY）：
- read: 读取 /workspace/agent/ 下的任意 .md 文件
- write: 写入 session_memory.md 或 skills/*.md
- list: 列出 /workspace/agent/ 下的文件目录
- cat: 读取任意文件（用于检查已有技能避免重复）
"""

from services.virtual_filesystem import VirtualFileSystem

MEMORY_FILE_PATH = "/workspace/agent/session_memory.md"
SKILLS_DIR = "/workspace/agent/skills"

# --- 工具 Schema ---

READ_SCHEMA = {
    "type": "function",
    "function": {
        "name": "read",
        "description": "读取 /workspace/agent/ 下的 Markdown 文件。用于查看现有会话记忆或已有技能文档，以便决定如何合并/更新。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径，如 /workspace/agent/session_memory.md 或 /workspace/agent/skills/nginx.md"
                }
            },
            "required": ["path"]
        }
    }
}

WRITE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "write",
        "description": "写入文件到 /workspace/agent/ 目录。用于写入 session_memory.md（会话记忆）或 skills/*.md（技能文档，如 skills/nginx-reverse-proxy.md）。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "文件路径，如 /workspace/agent/session_memory.md 或 /workspace/agent/skills/xxx.md"
                },
                "content": {
                    "type": "string",
                    "description": "要写入的完整 Markdown 格式内容"
                }
            },
            "required": ["path", "content"]
        }
    }
}

LIST_SCHEMA = {
    "type": "function",
    "function": {
        "name": "file_list",
        "description": "列出 /workspace/agent/ 下的文件目录。创建新技能前用此工具检查 skills/ 目录是否已存在同名文件。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "要列出的目录路径，如 /workspace/agent/ 或 /workspace/agent/skills/"
                }
            },
            "required": ["path"]
        }
    }
}

SESSION_MEMORY_TOOL_SCHEMAS = [READ_SCHEMA, WRITE_SCHEMA, LIST_SCHEMA]


# ── 执行函数 ────────────────────────────────────────────


def execute_read(agent_hash: str, path: str) -> str:
    """读取 agent workspace 下的任意文件"""
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    content = vfs.cat(path)
    if "Error: 文件不存在" in content:
        return "(空 — 文件不存在)"
    if content.startswith("Error:"):
        return content
    return content


def execute_list(agent_hash: str, path: str) -> str:
    """列出 agent workspace 下的文件目录"""
    vfs = VirtualFileSystem(agent_hash=agent_hash)
    try:
        items = vfs.ls(path)
        if not items:
            return "(空目录)"
        return "\n".join(items)
    except Exception as e:
        return f"Error: 列出目录失败: {e}"


MAX_WRITE_SIZE = 50 * 1024  # 50KB


def execute_write(agent_hash: str, path: str, content: str) -> str:
    """写入文件到 /workspace/agent/ 目录（覆写模式）"""
    if not content or not content.strip():
        return "Error: 内容不能为空"
    content_bytes = content.encode("utf-8")
    if len(content_bytes) > MAX_WRITE_SIZE:
        return f"Error: 内容过大 ({len(content_bytes)} bytes)，上限为 {MAX_WRITE_SIZE} bytes"

    # 安全检查：只允许写入 memory.md, session_memory.md, skills/*.md
    allowed = [
        MEMORY_FILE_PATH,
        "/workspace/agent/session_memory.md",
        "/workspace/agent/memory.md",
    ]
    if not any(path == a or path.startswith("/workspace/agent/skills/") for a in allowed):
        return f"Error: 不允许写入 {path}，仅允许写入 session_memory.md、memory.md、skills/*.md"

    vfs = VirtualFileSystem(agent_hash=agent_hash)
    return vfs.echo(content, path, append=False)
