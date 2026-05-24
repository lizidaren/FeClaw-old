"""
Agent 工具服务
提供 Agent 可调用的工具集：文件操作、bash、搜索等
"""

import os
import re
import json
import httpx
import logging
import nest_asyncio
import hashlib
import time
from dataclasses import dataclass
from datetime import datetime
from typing import List, Dict, Any, Optional

# nest_asyncio 仅在需要嵌套事件循环时按需应用（避免全局破坏 asyncio 保证）
_nest_asyncio_applied = False


def _ensure_nest_asyncio():
    """按需应用 nest_asyncio，仅在同步工具方法需要嵌套事件循环时调用"""
    global _nest_asyncio_applied
    if not _nest_asyncio_applied:
        nest_asyncio.apply()
        _nest_asyncio_applied = True

from config import settings
from services.tool_registry import tool  # noqa: E402
from models.database import SessionLocal, AgentProfile
from services.virtual_filesystem import VirtualFileSystem
from services.permission_service import PermissionService, Permission
from services.scheduler_service import (
    create_reminder,
    list_pending_tasks,
    cancel_task as scheduler_cancel_task,
    parse_time_string
)
from sqlalchemy import or_

logger = logging.getLogger(__name__)


@dataclass
class Step:
    """流式步骤 dataclass"""
    step_type: str  # "pre_tool" | "tool_call" | "tool_result" | "final"
    content: str
    tool_name: Optional[str] = None
    tool_args: Optional[Dict] = None
    tool_result: Optional[str] = None  # 工具执行结果

# 默认配置
DEFAULT_CONFIG = {
    'heartbeat.interval': 900,  # 15分钟
    'session.auto_load': True,
    'session.summary_trigger_count': 50,
    'streaming': True,
    'show_tool_calls': False,
    'deep_thinking': False,
}

# 白名单命令
ALLOWED_BASH_COMMANDS = {"mkdir", "ls", "cat", "grep", "find", "head", "tail", "wc", "echo", "pwd", "cd", "cp", "mv", "rm"}
# 危险命令黑名单
DENIED_PATTERNS = ["rm -rf", "dd ", "mkfs", ">/dev/", "2>&1"]

# 搜索缓存配置
SEARCH_CACHE_TTL_SECONDS = 300   # 5分钟内相同 query 不重复请求
SEARCH_CACHE_MAX_SIZE = 200      # 最多缓存 200 个 query


class AgentToolsService:
    # 类级搜索缓存：所有实例共享
    _search_cache: Dict[str, tuple] = {}

    def __init__(self, agent_hash: str):
        """
        初始化 Agent 工具服务

        Args:
            agent_hash: Agent 的 4 位 hash
        """
        self.agent_hash = agent_hash
        self._user_id = None
        self._agent_profile = None
        self.base_path = f"feclaw/agents/{self.agent_hash}/"
        self._vfs = VirtualFileSystem(agent_hash=agent_hash)
        self._storage = None
        self._perm_service = PermissionService(agent_hash)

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

    @property
    def storage(self):
        """懒加载 StorageService"""
        if self._storage is None:
            from services.storage_service import StorageService
            self._storage = StorageService()
        return self._storage

    @property
    def vfs(self) -> VirtualFileSystem:
        """公开 VFS 实例（供 AgentService 等外部服务引用）"""
        return self._vfs

    def _check_read(self, path: str) -> bool:
        """检查读权限"""
        return self._perm_service.check_permission(path, Permission.READ)

    def _check_write(self, path: str) -> bool:
        """检查写权限"""
        return self._perm_service.check_permission(path, Permission.WRITE)

    def _resolve(self, path: str) -> str:
        """
        将相对路径解析为 COS key
        path: workspace/, agent/, workspace/subdir/, workspace/subdir/file.txt 等
        """
        if ".." in path or path.startswith("/"):
            return None
        # 标准化：确保以 / 结尾用于目录，strip 后拼接到 base_path
        normalized = path.strip("/")
        return f"{self.base_path}{normalized}"

    def _list_dir(self, cos_prefix: str) -> List[str]:
        """列出 COS prefix 下的直接子项（文件和一级目录）"""
        try:
            objects = self.storage.list_objects(cos_prefix)
            if not objects:
                return []

            names = set()
            for obj in objects:
                key = obj["Key"]
                rel_path = key[len(cos_prefix):].lstrip("/")
                if "/" in rel_path:
                    # 取第一级目录
                    names.add(rel_path.split("/")[0] + "/")
                else:
                    names.add(rel_path)
            return sorted(names)
        except Exception as e:
            logger.warning(f"Failed to list directory {cos_prefix}: {e}")
            return []

    # ========== 文件工具 ==========

    @tool(description="读取 workspace 目录下的文件", category="file")
    def file_read(self, path: str) -> str:
        """从 COS 读取文件"""
        # 检查读权限
        if not self._check_read(path):
            current_perm = self._perm_service.get_permission(path)
            return f"Error: 无读权限 (当前权限: {current_perm}): {path}"

        key, err = self._vfs._resolve_path(path)
        if err:
            return err

        try:
            content = self.storage.get_file_content(key)
            if content is None:
                return f"Error: 文件不存在: {path}"
            return content.decode("utf-8")
        except Exception as e:
            return f"Error: 读取失败: {e}"

    @tool(description="写入内容到 workspace 目录下的文件", category="file")
    def file_write(self, path: str, content: str) -> str:
        """写入文件到 COS"""
        # 检查写权限
        if not self._check_write(path):
            current_perm = self._perm_service.get_permission(path)
            return f"Error: 无写权限 (当前权限: {current_perm}): {path}"

        key, err = self._vfs._resolve_path(path)
        if err:
            return err

        try:
            self.storage.put_object(key, content.encode("utf-8"))
            return f"OK: 已写入 {path}"
        except Exception as e:
            return f"Error: 写入失败: {e}"

    @tool(description="列出 workspace 目录下的文件", category="file")
    def file_list(self, dir: str = "") -> str:
        """列出 workspace 目录下的文件"""
        if ".." in dir:
            return "Error: 路径不允许 .."

        # 使用 VFS 解析路径并列出目录
        cos_prefix, err = self._vfs._resolve_to_dir_prefix(dir)
        if err:
            return err

        try:
            entries = self._vfs._parse_dir_contents(cos_prefix)
            if not entries:
                return "（空目录）"
            names = [e.name + "/" if e.type == "directory" else e.name for e in entries]
            return "\n".join(names)
        except Exception as e:
            return f"Error: 列出失败: {e}"

    @tool(description="删除 workspace 目录下的文件（禁止删除 agent/ 目录）", category="file")
    def file_delete(self, path: str) -> str:
        """从 COS 删除文件，禁止删除 agent/ 目录"""
        # 检查写权限
        if not self._check_write(path):
            current_perm = self._perm_service.get_permission(path)
            return f"Error: 无写权限 (当前权限: {current_perm}): {path}"

        key, err = self._vfs._resolve_path(path)
        if err:
            return err

        # 禁止删除 agent/ 目录
        if path.startswith("agent/") or "/agent/" in path:
            return "Error: 禁止删除 agent/ 目录"

        try:
            self.storage.delete_file_by_key(key)
            return f"OK: 已删除 {path}"
        except Exception as e:
            return f"Error: 删除失败: {e}"

    @tool(description="对文件进行精确的字符串替换修改。用 new_string 替换文件中第一个出现的 old_string。适用于修改参数、常量、函数调用等。对于简单修改比 file_write 更安全。", category="file")
    def edit(self, path: str, old_string: str, new_string: str) -> str:
        """
        对文件进行精确的字符串替换修改。
        找到第一个匹配的 old_string 并替换为 new_string。

        Args:
            path: 文件路径（相对或绝对路径，相对于 workspace）
            old_string: 要查找的旧字符串（必须完全匹配）
            new_string: 要替换的新字符串

        Returns:
            操作结果信息
        """
        try:
            # 通过 VFS 读取文件（支持 /workspace/ 和相对路径）
            content = self._vfs._read_file(path)
            if content.startswith("Error:"):
                return content

            if old_string not in content:
                return f"Error: 在文件中未找到匹配的字符串"

            if content.count(old_string) > 1:
                new_content = content.replace(old_string, new_string, 1)
            else:
                new_content = content.replace(old_string, new_string)

            # 通过 VFS 写回文件（使用 echo 覆盖写入）
            cos_key, err = self._vfs._resolve_path(path)
            if err:
                return err

            self._vfs.storage.put_object(cos_key, new_content.encode("utf-8"))

            return f"OK: 已替换 1 处，{len(new_content)} 字符"
        except Exception as e:
            return f"Error: 修改失败: {e}"

    # ========== 文本工具（P2）==========

    @tool(description="对长文本生成简洁摘要。传入需要总结的文本，返回精简后的摘要。", category="code")
    def text_summarize(self, content: str) -> str:
        """
        对长文本生成简洁摘要，使用 DeepSeek。

        Args:
            content: 要总结的文本

        Returns:
            摘要文本
        """
        if not settings.DEEPSEEK_API_KEY:
            return "Error: DEEPSEEK_API_KEY 未配置"

        # 限制输入长度
        if len(content) > 5000:
            content = content[:5000] + "..."

        try:
            with httpx.Client(timeout=60.0) as client:
                response = client.post(
                    "https://api.deepseek.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": "deepseek-chat",
                        "messages": [
                            {"role": "system", "content": "你是一个文本摘要助手。请对用户提供的文本生成简洁、准确的摘要。保留关键信息和要点，去除冗余内容。摘要应简明扼要。"},
                            {"role": "user", "content": f"请总结以下文本：\n\n{content}"}
                        ]
                    }
                )
                response.raise_for_status()
                result = response.json()
                summary = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                return summary.strip() or "(生成摘要失败)"
        except Exception as e:
            logger.error(f"[text_summarize] 摘要失败: {e}")
            return f"Error: 摘要失败: {e}"

    @tool(description="翻译文本到目标语言。默认翻译为中文。", category="code")
    def text_translate(self, content: str, target_language: Optional[str] = "中文") -> str:
        """
        翻译文本到目标语言，使用 DeepSeek。

        Args:
            content: 要翻译的文本
            target_language: 目标语言，默认"中文"

        Returns:
            翻译后的文本
        """
        if not settings.DEEPSEEK_API_KEY:
            return "Error: DEEPSEEK_API_KEY 未配置"

        try:
            with httpx.Client(timeout=60.0) as client:
                response = client.post(
                    "https://api.deepseek.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": "deepseek-chat",
                        "messages": [
                            {"role": "system", "content": f"你是一个翻译助手。请将用户提供的文本翻译为{target_language}。只返回翻译结果，不要添加任何解释。"},
                            {"role": "user", "content": content}
                        ]
                    }
                )
                response.raise_for_status()
                result = response.json()
                translated = result.get("choices", [{}])[0].get("message", {}).get("content", "")
                return translated.strip() or "(翻译失败)"
        except Exception as e:
            logger.error(f"[text_translate] 翻译失败: {e}")
            return f"Error: 翻译失败: {e}"

    @tool(description="根据提示词生成图片（文生图）。使用火山引擎 Doubao Seedream 5.0 模型。", category="code")
    def image_generate(self, prompt: str, size: Optional[str] = "2K") -> str:
        """
        根据提示词生成图片，使用火山引擎 Doubao Seedream 5.0。

        Args:
            prompt: 图片生成提示词
            size: 图片尺寸，默认"2K"

        Returns:
            生成的图片 URL
        """
        if not settings.DOUBAO_API_KEY:
            return "Error: DOUBAO_API_KEY 未配置"

        try:
            with httpx.Client(timeout=120.0) as client:
                response = client.post(
                    "https://ark.cn-beijing.volces.com/api/v3/images/generations",
                    headers={
                        "Authorization": f"Bearer {settings.DOUBAO_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": settings.DOUBAO_SEEDREAM_MODEL,
                        "prompt": prompt,
                        "size": size,
                        "response_format": "url",
                        "watermark": False
                    }
                )
                response.raise_for_status()
                result = response.json()
                # Seedream 返回格式: {"data": [{"url": "https://..."}]}
                images = result.get("data", [])
                if images and images[0].get("url"):
                    return images[0]["url"]
                return f"Error: 未获取到图片 URL，响应: {json.dumps(result)}"
        except Exception as e:
            logger.error(f"[image_generate] 生成失败: {e}")
            return f"Error: 图片生成失败: {e}"

    @tool(description="将 HTML 内容写入 VFS 文件，返回文件路径。用于生成可预览的 HTML 页面。", category="code")
#     def html_render(self, content: str, filename: Optional[str] = None) -> str:
#         """
#         将 HTML 内容写入 VFS 文件，返回可访问的 URL。
#
#         Args:
#             content: HTML 内容
#             filename: 文件名（可选），默认自动生成
#
#         Returns:
#             文件路径
#         """
#         if not filename:
#             filename = f"render_{int(time.time())}.html"
#
#         path = f"html/{filename}"
#         return self.file_write(path, content)

    # ========== Bash 工具 ==========

    @tool(description='执行 bash 命令。支持：mkdir, ls, cat, grep, find, head, tail, wc, echo, pwd, cd, cp, mv, rm, python3（在沙箱中执行Python代码，支持 python3 -c "code" 单行执行和 python3 script.py 脚本执行，可访问 /workspace/ 目录下的文件）', category="code")
    def bash(self, command: str) -> str:
        """执行 bash 命令（委托给 VirtualFileSystem 或 Python 沙箱）"""
        stripped = command.strip()

        # 强制白名单检查：提取命令名并验证
        cmd_parts = stripped.split()
        if cmd_parts:
            cmd_name = cmd_parts[0]
            # 处理管道和重定向前的命令名
            if cmd_name in ("python3", "python") or stripped.startswith("python3 ") or stripped.startswith("python "):
                pass  # Python 命令单独处理
            elif cmd_name not in ALLOWED_BASH_COMMANDS:
                return f"Error: 命令 '{cmd_name}' 不在允许的白名单中。允许的命令: {', '.join(sorted(ALLOWED_BASH_COMMANDS))} | python3"

        # 检测 Python 命令（直接开头）
        if stripped.startswith("python3 ") or stripped.startswith("python ") or stripped == "python3" or stripped == "python":
            return self._exec_python(stripped)

        # 检测包含 python3/python 的复合命令（如 "cd /workspace && python3 script.py"）
        if " python3 " in stripped or " python " in stripped or stripped.endswith(" python3") or stripped.endswith(" python"):
            return self._exec_python_compound(stripped)

        # FUSE 模式：用 sandbox 的真实 bash 执行
        from services.vfs_fuse_daemon import check_fuse_available
        if check_fuse_available() and self._has_active_sandbox():
            return self._exec_bash_in_sandbox(stripped)

        # 有活跃 sandbox 且是文件操作时，失效 MetadataCache 确保缓存与 sandbox 一致
        if self._has_active_sandbox() and self._is_file_operation(stripped):
            from services.cache_manager import MetadataCache
            meta_cache = MetadataCache()
            meta_cache.invalidate_all()

        return self._vfs.execute(command)

    def _has_active_sandbox(self) -> bool:
        """检查是否有活跃的 sandbox"""
        return hasattr(self, "_sandbox")

    def _is_file_operation(self, command: str) -> bool:
        """检查命令是否涉及文件操作且目标路径以 /workspace 开头"""
        file_ops = {"cat", "echo", "cp", "mv", "rm", "touch", "head", "tail",
                    "grep", "find", "wc", "sort", "uniq", "sed", "awk", "cut", "diff"}
        parts = command.strip().split()
        first_word = parts[0] if parts else ""
        return first_word in file_ops and "/workspace" in command

    def _exec_python_compound(self, command: str) -> str:
        """处理包含 Python 的复合命令（支持 && 分隔）

        cd 和非 python 命令用 VFS 执行，python 命令从 VFS 读取脚本内容后执行。
        Python 脚本始终从 VFS 根目录（/workspace）执行，以避免相对路径问题。
        """
        import re

        parts = [p.strip() for p in command.split("&&")]
        vfs_commands = []
        python_cmd = None

        for part in parts:
            if not part:
                continue
            if (part.startswith("python3 ") or part.startswith("python ")) and ".py" in part:
                # Python 脚本命令（最后一个 python 命令会被执行）
                python_cmd = part
            else:
                # cd 和其他命令通过 VFS 执行（更新 _cwd 等状态）
                vfs_commands.append(part)

        # 执行非 Python 的 VFS 命令（包括 cd）
        for cmd in vfs_commands:
            self._vfs.execute(cmd)

        if not python_cmd:
            return "(无 Python 命令)"

        # 初始化沙箱（原生沙箱，稳定）
        if not hasattr(self, "_sandbox"):
            from services.sandbox_manager import SandboxManager
            self._sandbox = SandboxManager(self._vfs, self.user_id)

        # 提取脚本路径，从 VFS 读取内容后执行
        m = re.match(r'^python3?\s+(.+\.py)\s*$', python_cmd.strip())
        if m:
            script_path = m.group(1).strip()
            # 相对路径拼上 VFS 根目录 /workspace
            if not script_path.startswith('/'):
                script_path = "/workspace/" + script_path
            content = self._vfs.cat(script_path)
            if content.startswith("[Error") or not content:
                return f"(文件不存在或读取失败: {script_path})\n{content}"
            # Python 脚本始终从 VFS 根目录执行，避免相对路径问题
            result = self._sandbox.exec_code(content, timeout=300, cwd="/workspace")
        else:
            # 其他 python3 命令（如 python3 -c）
            result = self._sandbox.exec_command(python_cmd, cwd="/workspace")

        output = ""
        if result.stdout:
            output += result.stdout
        if result.stderr:
            output += ("\n" if output else "") + f"[stderr] {result.stderr}"
        if result.timed_out:
            output += "\n[执行超时]"
        if result.exit_code != 0:
            output += f"\n[退出码: {result.exit_code}]"

        if hasattr(self._sandbox, '_sync_local_to_vfs'):
            self._sandbox._sync_local_to_vfs()
        return output if output else "(无输出)"

    def _exec_python(self, command: str) -> str:
        """执行 Python 命令（通过沙箱）

        支持:
        - python3 -c "code"       → 直接执行代码
        - python3 script.py       → 从 VFS 读取脚本内容，执行
        - python3 (无参数)         → 交互模式（当前返回提示）
        """
        if not hasattr(self, "_sandbox"):
            # 优先使用原生沙箱（稳定），WASM 沙箱暂不使用（stdout 捕获有 bug）
            from services.sandbox_manager import SandboxManager
            self._sandbox = SandboxManager(self._vfs, self.user_id)

        import re

        # python3 -c "code" 模式
        m = re.match(r'^python3?\s+-c\s+["\'](.+?)["\']', command, re.DOTALL)
        if m:
            code = m.group(1)
            result = self._sandbox.exec_code(code)
        else:
            # python3 script.py 模式 → 从 VFS 读取脚本内容再执行
            m2 = re.match(r'^python3?\s+(.+\.py)\s*$', command.strip())
            if m2:
                script_path = m2.group(1).strip()
                # 相对路径拼上当前 VFS cwd
                if not script_path.startswith('/'):
                    script_path = self._vfs._cwd.rstrip('/') + '/' + script_path
                # 从 VFS 读取文件内容（VFS 会从 COS 读取）
                try:
                    content = self._vfs.cat(script_path)
                    if content.startswith("[Error") or not content:
                        return f"(文件不存在或读取失败: {script_path})\n{content}"
                    result = self._sandbox.exec_code(content, timeout=300)
                except Exception as e:
                    return f"(读取脚本文件失败: {e})"
            else:
                # 其他 python3 命令（无参数等）→ 直接执行
                result = self._sandbox.exec_code(command)

        output = ""
        if result.stdout:
            output += result.stdout
        if result.stderr:
            output += ("\n" if output else "") + f"[stderr] {result.stderr}"
        if result.timed_out:
            output += "\n[执行超时]"
        if result.exit_code != 0:
            output += f"\n[退出码: {result.exit_code}]"

        # 同步修改回 VFS
        if hasattr(self._sandbox, '_sync_local_to_vfs'):
            self._sandbox._sync_local_to_vfs()

        return output if output else "(无输出)"

    def _exec_bash_in_sandbox(self, command: str) -> str:
        """在沙箱中使用真实 bash 执行命令（FUSE 模式）"""
        import shlex

        if not hasattr(self, "_sandbox"):
            from services.sandbox_manager import SandboxManager
            self._sandbox = SandboxManager(self._vfs, self.user_id)
            self._sandbox.agent_hash = getattr(self._vfs, 'agent_id', None) or ''

        result = self._sandbox.exec_command(
            f"/bin/bash -c {shlex.quote(command)}",
            timeout=30,
        )
        output = ""
        if result.stdout:
            output += result.stdout
        if result.stderr:
            output += ("\n" if output else "") + f"[stderr] {result.stderr}"
        if result.timed_out:
            output += "\n[执行超时]"
        return output if output else "(no output)"

    @tool(description="在后台持续运行 Python 代码，返回 task_id", category="code")
    def python_background(self, code: str, name: str = None, port: int = None) -> str:
        """在后台持续运行 Python 代码"""
        if not hasattr(self, "_sandbox"):
            try:
                from services.wasm_python import WasmPythonSandbox
                self._sandbox = WasmPythonSandbox(self._vfs, self.user_id)
            except Exception:
                from services.sandbox_manager import SandboxManager
                self._sandbox = SandboxManager(self._vfs, self.user_id)

        task_id = self._sandbox.start_background(code, name, port)
        if task_id.startswith("Error:"):
            return task_id

        return f"OK: 后台任务已启动，task_id={task_id}"

    @tool(description="列出所有后台 Python 任务", category="code")
    def python_task_list(self) -> str:
        """列出所有后台 Python 任务"""
        if not hasattr(self, "_sandbox"):
            return "(无后台任务)"

        tasks = self._sandbox.list_background_tasks()
        if not tasks:
            return "(无后台任务)"

        lines = []
        for task in tasks:
            status = "运行中" if task["running"] else f"已结束(退出码:{task['exit_code']})"
            port_info = f", 端口:{task['port']}" if task["port"] else ""
            lines.append(f"[{task['task_id']}] {task['name']} - {status}{port_info}")

        return "\n".join(lines)

    @tool(description="停止后台 Python 任务", category="code")
    def python_task_stop(self, task_id: str) -> str:
        """停止后台任务"""
        if not hasattr(self, "_sandbox"):
            return "Error: 沙箱未初始化"

        success = self._sandbox.stop_background(task_id)
        if success:
            return f"OK: 已停止任务 {task_id}"
        return f"Error: 停止任务失败或任务不存在"

    @tool(description="获取后台 Python 任务的输出", category="code")
    def python_task_output(self, task_id: str, lines: int = 50) -> str:
        """获取后台任务输出"""
        if not hasattr(self, "_sandbox"):
            return "Error: 沙箱未初始化"

        output = self._sandbox.get_task_output(task_id, lines)
        return output if output else "(无输出)"

    # ========== 搜索工具（四级架构） ==========

    @tool(description="网页搜索，支持四级搜索: raw(原始数据~1s) / quick(快速验证~2s) / balanced(均衡推荐~4s) / deep(深度研究~15s) / auto(自动选择)", category="web")
    async def web_search(
        self,
        query: str,
        level: str = "balanced",
        use_cache: bool = True
    ) -> str:
        """
        网页搜索，支持四级搜索服务。

        Args:
            query: 搜索关键词
            level: 搜索级别
                - "raw": L0 原始数据（腾讯搜狗，~1s，未清洗）
                - "quick": L1 快速验证（腾讯+DeepSeek清洗，~2s）
                - "balanced": L2 均衡搜索（Qwen3.5-Flash联网，~4s，默认推荐）
                - "deep": L3 深度研究（Kimi k2.6联网，~15s）
                - "auto": 自动选择（根据查询长度决定）
            use_cache: 是否使用缓存（默认 True）

        Returns:
            搜索结果文本
        """
        import time

        # 自动选择级别
        if level == "auto":
            query_len = len(query)
            if query_len < 10:
                level = "quick"
            elif query_len < 50:
                level = "balanced"
            else:
                level = "deep"

        # 向后兼容旧级别名
        level_map = {"minimal": "raw", "advanced": "balanced", "research": "deep"}
        level = level_map.get(level, level)

        # 检查缓存
        if use_cache:
            cached_result = self._get_cached_search(query, level)
            if cached_result:
                return f"{cached_result}\n\n💾 (缓存命中)"

        start_time = time.time()
        result = None
        service_name = ""

        if level == "raw":
            result = await self._search_tencent(query)
            service_name = "腾讯搜狗(原始)"
        elif level == "quick":
            result = await self._search_tencent_deepseek(query)
            service_name = "腾讯+DeepSeek"
        elif level == "balanced":
            result = await self._search_qwen(query)
            service_name = "Qwen3.5-Flash"
        elif level == "deep":
            result = await self._search_kimi(query)
            service_name = "Kimi k2.6"
        else:
            return f"Error: 未知的搜索级别 '{level}'，可选: raw, quick, balanced, deep, auto"

        elapsed_sec = (time.time() - start_time)

        # 检查结果，失败时尝试降级
        if result.startswith("Error:"):
            # 尝试降级
            fallback_result = await self._try_fallback_search_async(query, level, start_time)
            if fallback_result:
                return fallback_result
            return f"{result} | 耗时: {elapsed_sec:.1f}s [{service_name}]"

        # 成功，写入缓存
        if use_cache:
            self._set_cached_search(query, level, result)

        return f"{result}\n\n⏱️ 耗时: {elapsed_sec:.1f}s | 级别: {level} ({service_name})"

    async def _search_tencent(self, query: str) -> str:
        """
        L1 极简搜索：腾讯搜索
        - 速度：~1s
        - 返回：原始搜索结果（多条）
        """
        import json

        if not settings.TENCENT_SEARCH_API_KEY:
            return "Error: 腾讯搜索 API Key 未配置（TENCENT_SEARCH_API_KEY）"

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    settings.TENCENT_SEARCH_URL,
                    headers={
                        "Authorization": f"Bearer {settings.TENCENT_SEARCH_API_KEY}",
                        "Content-Type": "application/json; charset=utf-8",
                    },
                    json={"Query": query}
                )
                resp.raise_for_status()
                data = resp.json()

                if "Response" not in data:
                    return f"Error: 响应格式异常"

                response_data = data["Response"]

                # 检查错误
                if "Error" in response_data:
                    return f"Error: {response_data['Error'].get('Code', 'Unknown')}: {response_data['Error'].get('Message', '')}"

                pages = response_data.get("Pages", [])
                if not pages:
                    return f"未找到与「{query}」相关的结果"

                # 格式化结果
                results = []
                for i, page in enumerate(pages[:8], 1):
                    try:
                        page_data = json.loads(page)
                        title = page_data.get("title", "")
                        passage = page_data.get("passage", "")
                        url = page_data.get("url", "")
                        site = page_data.get("site", "")
                        score = page_data.get("score", 0)

                        results.append(
                            f"【{i}】{title}\n"
                            f"   评分: {score:.2f} | 来源: {site}\n"
                            f"   {passage}\n"
                            f"   链接: {url}"
                        )
                    except:
                        continue

                if not results:
                    return f"未找到与「{query}」相关的结果"

                return f"🔍 搜索「{query}」(腾讯搜狗)\n\n" + "\n\n".join(results)

        except Exception as e:
            return f"Error: 腾讯搜索失败: {e}"

    async def _search_tencent_deepseek(self, query: str) -> str:
        """
        L1 快速验证：腾讯搜索 + DeepSeek V4 Flash 清洗
        - 速度：~2s
        - 返回：LLM 整理后的核心事实
        """
        # Step 1: 腾讯原始搜索
        raw_result = await self._search_tencent(query)
        if raw_result.startswith("Error:"):
            return raw_result

        # Step 2: DeepSeek 清洗
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                ds_prompt = (
                    f"根据以下关于「{query}」的搜索结果，"
                    f"提取核心事实（时间、地点、数据等），保持简洁客观。如果搜索结果与查询无关请如实说明。\n\n{raw_result}"
                )
                resp = await client.post(
                    "https://api.deepseek.com/chat/completions",
                    headers={
                        "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": "deepseek-v4-flash",
                        "messages": [{"role": "user", "content": ds_prompt}],
                        "thinking": {"type": "disabled"},
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                cleaned = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                if cleaned:
                    return f"🔍 搜索「{query}」(腾讯+DeepSeek)\n\n{cleaned}"
                return raw_result
        except Exception as e:
            # DeepSeek 清洗失败，返回原始结果
            return raw_result + f"\n\n(DeepSeek 清洗失败: {e})"

    async def _search_qwen(self, query: str) -> str:
        """
        L2 均衡搜索：Qwen3.5-Flash 联网搜索
        - 速度：~4s
        - 返回：LLM 总结的搜索结果
        """
        import os

        qwen_key = os.getenv("QWEN_VL_KEY", "sk-350794ee23df4d5ebbb3c5c7f166d6fe")
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {qwen_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": "qwen3.5-flash",
                        "messages": [
                            {"role": "system", "content": "你是搜索助手。直接输出搜索结果中的核心事实，不要添加任何开场白，立即给出信息。"},
                            {"role": "user", "content": query},
                        ],
                        "enable_search": True,
                        "thinking": {"type": "disabled"},
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                if content:
                    return f"🔍 搜索「{query}」(Qwen3.5-Flash)\n\n{content}"
                return f"(搜索结果为空)"
        except Exception as e:
            return f"Error: Qwen 搜索失败: {e}"

    async def _search_kimi(self, query: str) -> str:
        """
        L3 深度研究：Kimi
        - 速度：~15s
        - 返回：LLM 总结的搜索结果
        """
        if not settings.KIMI_API_KEY:
            return "Error: Kimi API Key 未配置（KIMI_API_KEY）"

        KIMI_WEB_SEARCH_TOOL = {
            "type": "builtin_function",
            "function": {"name": "$web_search"}
        }

        endpoint = f"{settings.KIMI_BASE_URL.rstrip('/')}/chat/completions"
        messages = [{"role": "user", "content": query}]

        async with httpx.AsyncClient(timeout=60.0) as client:
            for round_num in range(3):
                try:
                    resp = await client.post(
                        endpoint,
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {settings.KIMI_API_KEY}"
                        },
                        json={
                            "model": settings.KIMI_MODEL,
                            "messages": messages,
                            "tools": [KIMI_WEB_SEARCH_TOOL],
                            "thinking": {"type": "disabled"}  # $web_search 必须禁用思考
                        }
                    )
                    resp.raise_for_status()
                    data = resp.json()

                    choice = data.get("choices", [{}])[0]
                    message = choice.get("message", {})
                    text = message.get("content", "")
                    tool_calls = message.get("tool_calls", [])

                    if choice.get("finish_reason") != "tool_calls" or not tool_calls:
                        return f"🔍 搜索「{query}」(Kimi)\n\n{text or '（无搜索结果）'}"

                    # 有 tool_calls，继续调用搜索
                    messages.append({
                        "role": "assistant",
                        "content": message.get("content", ""),
                        "tool_calls": tool_calls
                    })
                    for tc in tool_calls:
                        tid = tc.get("id", "").strip()
                        if tid:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tid,
                                "name": tc.get("function", {}).get("name", "$web_search"),
                                "content": tc.get("function", {}).get("arguments", "{}")
                            })
                except Exception as e:
                    return f"Error: Kimi 搜索失败: {e}"

        return "（搜索超时）"

    async def _search_baidu(self, query: str) -> str:
        """
        L3 研究级搜索：百度千帆
        - 速度：~40s
        - 返回：深度分析 + 引用
        """
        if not settings.BAIDU_SEARCH_API_KEY:
            return "Error: 百度搜索 API Key 未配置（BAIDU_SEARCH_API_KEY）"

        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                resp = await client.post(
                    settings.BAIDU_SEARCH_URL,
                    headers={
                        "Authorization": f"Bearer {settings.BAIDU_SEARCH_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "messages": [{"role": "user", "content": query}],
                        "stream": False,
                        "model": "ernie-3.5-8k",
                        "web_search": {
                            "enable": True,
                            "enable_citation": True,
                            "search_num": 10,
                            "reference_num": 5
                        }
                    }
                )
                resp.raise_for_status()
                data = resp.json()

                if "choices" in data and len(data["choices"]) > 0:
                    content = data["choices"][0].get("message", {}).get("content", "")
                    return f"🔍 搜索「{query}」(百度千帆深度搜索)\n\n{content}"
                else:
                    return f"Error: 百度搜索响应格式异常"

        except Exception as e:
            return f"Error: 百度搜索失败: {e}"

    # ========== 多引擎搜索（三级架构） ==========

    # 搜索缓存相关方法
    @classmethod
    def _get_search_cache_key(cls, query: str, level: str) -> str:
        """生成缓存 key（归一化 query + level）"""
        normalized = query.strip().lower()
        return hashlib.md5(f"{level}:{normalized}".encode()).hexdigest()

    @classmethod
    def _get_cached_search(cls, query: str, level: str) -> Optional[str]:
        """检查缓存是否有效"""
        key = cls._get_search_cache_key(query, level)
        if key in cls._search_cache:
            ts, result = cls._search_cache[key]
            if time.time() - ts < SEARCH_CACHE_TTL_SECONDS:
                return result
            else:
                del cls._search_cache[key]
        return None

    @classmethod
    def _set_cached_search(cls, query: str, level: str, result: str):
        """写入缓存（自动清理超量缓存）"""
        key = cls._get_search_cache_key(query, level)
        cls._search_cache[key] = (time.time(), result)
        # 超过最大容量时清理最老的条目
        if len(cls._search_cache) > SEARCH_CACHE_MAX_SIZE:
            oldest_key = min(cls._search_cache, key=lambda k: cls._search_cache[k][0])
            del cls._search_cache[oldest_key]

    @classmethod
    def get_search_cache_stats(cls) -> Dict[str, Any]:
        """获取缓存统计"""
        now = time.time()
        valid = sum(1 for ts, _ in cls._search_cache.values() if now - ts < SEARCH_CACHE_TTL_SECONDS)
        return {
            "total_entries": len(cls._search_cache),
            "valid_entries": valid,
            "ttl_seconds": SEARCH_CACHE_TTL_SECONDS,
            "max_size": SEARCH_CACHE_MAX_SIZE
        }

    @classmethod
    def clear_search_cache(cls) -> None:
        """清空搜索缓存"""
        cls._search_cache.clear()

    # multi_web_search 已禁用，请使用 web_search 工具
    # @tool(description="多引擎并行网页搜索，同时查询 Kimi + Bing CN + DuckDuckGo，聚合去重后返回，覆盖率更高", category="web")
    def multi_web_search(
        self,
        query: str,
        level: str = "auto",
        count: int = 8,
        use_cache: bool = True
    ) -> str:
        """
        网页搜索工具，支持三级搜索服务

        Args:
            query: 搜索查询
            level: 搜索级别
                - "minimal": L1 极简搜索（腾讯搜狗，~0.6s，原始结果多条来源）
                - "advanced": L2 高级搜索（Kimi 128k，~15s，LLM 智能总结）
                - "research": L3 研究级搜索（百度千帆，~39s，深度分析带引用）
                - "auto": 自动选择（默认，根据查询特征智能判断）
            count: 结果数量上限（仅 L1 使用）
            use_cache: 是否使用缓存（默认 True，5分钟内相同查询不重复请求）

        Returns:
            搜索结果文本（包含耗时信息）
        """
        import time

        # 自动选择级别
        if level == "auto":
            level = self._auto_select_search_level(query)

        # 检查缓存
        if use_cache:
            cached_result = self._get_cached_search(query, level)
            if cached_result:
                return f"{cached_result}\n\n💾 (缓存命中)"

        start_time = time.time()

        # 根据级别调用对应搜索服务
        if level == "minimal":
            result = self._search_tencent_sync(query, count)
            service_name = "腾讯搜狗"
        elif level == "advanced":
            result = self._search_kimi_sync(query)
            service_name = "Kimi"
        elif level == "research":
            result = self._search_baidu_sync(query)
            service_name = "百度千帆"
        else:
            return f"Error: 未知的搜索级别 '{level}'，可选: minimal, advanced, research, auto"

        elapsed_ms = int((time.time() - start_time) * 1000)
        elapsed_sec = elapsed_ms / 1000

        # 添加耗时信息
        if result.startswith("Error:"):
            # 错误情况，尝试降级
            fallback_result = self._try_fallback_search(query, level, start_time)
            if fallback_result:
                return fallback_result
            return f"{result} | 耗时: {elapsed_sec:.1f}s [{service_name}]"

        # 成功结果，写入缓存
        if use_cache:
            self._set_cached_search(query, level, result)

        return f"{result}\n\n⏱️ 耗时: {elapsed_sec:.1f}s | 级别: {level} ({service_name})"

    def _auto_select_search_level(self, query: str) -> str:
        """
        自动选择搜索级别

        选择逻辑：
        - 短查询（<10字符）→ quick（简单问题，快速验证）
        - 研究关键词（分析、比较、研究、深度、详细等）→ deep
        - 默认 → balanced（平衡速度和质量）
        """
        query_len = len(query)
        query_lower = query.lower()

        # 深度研究级关键词
        deep_keywords = [
            "分析", "比较", "研究", "深度", "详细", "全面",
            "调研", "报告", "综述", "evaluate", "compare",
            "analyze", "research", "deep", "comprehensive"
        ]

        # 快速验证级关键词（适合简单查询）
        quick_keywords = [
            "是什么", "定义", "多少", "何时", "who", "when",
            "what is", "how much", "简单", "快速"
        ]

        # 检查关键词
        for kw in deep_keywords:
            if kw in query_lower:
                return "deep"

        for kw in quick_keywords:
            if kw in query_lower:
                return "quick"

        # 基于长度判断
        if query_len < 10:
            return "quick"
        elif query_len > 100 or "?" in query or "？" in query:
            return "deep"

        return "balanced"

    def _try_fallback_search(self, query: str, failed_level: str, original_start_time: float) -> str:
        """
        搜索失败时尝试降级到其他级别

        降级顺序：
        - deep 失败 → balanced → quick → bing_fallback
        - balanced 失败 → quick → bing_fallback
        - quick 失败 → bing_fallback
        - raw 失败 → bing_fallback
        """
        import time

        # 向后兼容旧级别名
        level_map = {"research": "deep", "advanced": "balanced", "minimal": "quick"}
        failed_level = level_map.get(failed_level, failed_level)

        fallback_order = {
            "deep": ["balanced", "quick", "bing_fallback"],
            "balanced": ["quick", "bing_fallback"],
            "quick": ["bing_fallback"],
            "raw": ["bing_fallback"],
        }

        fallback_levels = fallback_order.get(failed_level, [])
        for fallback_level in fallback_levels:
            try:
                if fallback_level == "quick":
                    result = self._search_tencent_sync(query)
                    service_name = "腾讯搜狗(降级)"
                elif fallback_level == "balanced":
                    result = self._search_kimi_sync(query)
                    service_name = "Kimi(降级)"
                elif fallback_level == "bing_fallback":
                    result = self._search_bing_fallback(query)
                    service_name = "Bing CN(无需API)"
                else:
                    continue

                if not result.startswith("Error:"):
                    elapsed_sec = (time.time() - original_start_time)
                    return f"{result}\n\n⏱️ 耗时: {elapsed_sec:.1f}s | 级别: {fallback_level} ({service_name})"
            except Exception:
                continue

        return None  # 所有降级都失败

    async def _try_fallback_search_async(self, query: str, failed_level: str, original_start_time: float) -> str:
        """
        搜索失败时尝试降级到其他级别（异步版本）

        降级顺序：
        - deep 失败 → balanced → quick → bing_fallback
        - balanced 失败 → quick → bing_fallback
        - quick 失败 → bing_fallback
        - raw 失败 → bing_fallback
        """
        import time

        # 向后兼容旧级别名
        level_map = {"research": "deep", "advanced": "balanced", "minimal": "quick"}
        failed_level = level_map.get(failed_level, failed_level)

        fallback_order = {
            "deep": ["balanced", "quick", "bing_fallback"],
            "balanced": ["quick", "bing_fallback"],
            "quick": ["bing_fallback"],
            "raw": ["bing_fallback"],
        }

        fallback_levels = fallback_order.get(failed_level, [])
        for fallback_level in fallback_levels:
            try:
                if fallback_level == "quick":
                    result = await self._search_tencent(query)
                    service_name = "腾讯搜狗(降级)"
                elif fallback_level == "balanced":
                    result = await self._search_qwen(query)
                    service_name = "Qwen(降级)"
                elif fallback_level == "bing_fallback":
                    result = await self._search_bing_fallback_async(query)
                    service_name = "Bing CN(无需API)"
                else:
                    continue

                if not result.startswith("Error:"):
                    elapsed_sec = (time.time() - original_start_time)
                    return f"{result}\n\n⏱️ 耗时: {elapsed_sec:.1f}s | 级别: {fallback_level} ({service_name})"
            except Exception:
                continue

        return None  # 所有降级都失败

    def _search_tencent_sync(self, query: str, count: int = 8) -> str:
        """
        L1 极简搜索：腾讯搜狗（同步版本）

        特点：~0.6s，原始搜索结果，多条来源
        """
        import json
        import asyncio

        if not settings.TENCENT_SEARCH_API_KEY:
            return "Error: 腾讯搜索 API Key 未配置（TENCENT_SEARCH_API_KEY）"

        async def _async_search():
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    settings.TENCENT_SEARCH_URL,
                    headers={
                        "Authorization": f"Bearer {settings.TENCENT_SEARCH_API_KEY}",
                        "Content-Type": "application/json; charset=utf-8",
                    },
                    json={"Query": query}
                )
                resp.raise_for_status()
                data = resp.json()

                if "Response" not in data:
                    return f"Error: 响应格式异常"

                response_data = data["Response"]

                if "Error" in response_data:
                    return f"Error: {response_data['Error'].get('Code', 'Unknown')}: {response_data['Error'].get('Message', '')}"

                pages = response_data.get("Pages", [])
                if not pages:
                    return f"未找到与「{query}」相关的结果"

                results = []
                for i, page in enumerate(pages[:count], 1):
                    try:
                        page_data = json.loads(page)
                        title = page_data.get("title", "")
                        passage = page_data.get("passage", "")
                        url = page_data.get("url", "")
                        site = page_data.get("site", "")
                        score = page_data.get("score", 0)

                        results.append(
                            f"【{i}】{title}\n"
                            f"   评分: {score:.2f} | 来源: {site}\n"
                            f"   {passage[:200]}{'...' if len(passage) > 200 else ''}\n"
                            f"   链接: {url}"
                        )
                    except:
                        continue

                if not results:
                    return f"未找到与「{query}」相关的结果"

                return f"🔍 搜索「{query}」(腾讯搜狗 L1)\n\n" + "\n\n".join(results)

        try:
            _ensure_nest_asyncio()
            # TODO: 同步方法中创建临时事件循环是 workaround，应改为 async 或使用 trio.to_thread
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                return loop.run_until_complete(_async_search())
            finally:
                loop.close()
        except Exception as e:
            return f"Error: 腾讯搜索失败: {e}"

    def _search_kimi_sync(self, query: str) -> str:
        """
        L2 高级搜索：Kimi 128k（同步版本）

        特点：~15s，LLM 智能总结
        """
        import asyncio

        if not settings.KIMI_API_KEY:
            return "Error: Kimi API Key 未配置（KIMI_API_KEY）"

        KIMI_WEB_SEARCH_TOOL = {
            "type": "builtin_function",
            "function": {"name": "$web_search"}
        }

        endpoint = f"{settings.KIMI_BASE_URL.rstrip('/')}/chat/completions"

        async def _async_search():
            messages = [{"role": "user", "content": query}]

            async with httpx.AsyncClient(timeout=60.0) as client:
                for round_num in range(3):
                    try:
                        resp = await client.post(
                            endpoint,
                            headers={
                                "Content-Type": "application/json",
                                "Authorization": f"Bearer {settings.KIMI_API_KEY}"
                            },
                            json={
                                "model": settings.KIMI_MODEL,
                                "messages": messages,
                                "tools": [KIMI_WEB_SEARCH_TOOL]
                            }
                        )
                        resp.raise_for_status()
                        data = resp.json()

                        choice = data.get("choices", [{}])[0]
                        message = choice.get("message", {})
                        text = message.get("content", "")
                        tool_calls = message.get("tool_calls", [])

                        if choice.get("finish_reason") != "tool_calls" or not tool_calls:
                            return f"🔍 搜索「{query}」(Kimi L2)\n\n{text or '（无搜索结果）'}"

                        # 有 tool_calls，继续调用搜索
                        messages.append({
                            "role": "assistant",
                            "content": message.get("content", ""),
                            "tool_calls": tool_calls
                        })
                        for tc in tool_calls:
                            tid = tc.get("id", "").strip()
                            if tid:
                                messages.append({
                                    "role": "tool",
                                    "tool_call_id": tid,
                                    "name": tc.get("function", {}).get("name", "$web_search"),
                                    "content": tc.get("function", {}).get("arguments", "{}")
                                })
                    except Exception as e:
                        return f"Error: Kimi 搜索失败: {e}"

            return "（搜索超时）"

        try:
            _ensure_nest_asyncio()
            # TODO: 同步方法中创建临时事件循环是 workaround，应改为 async 或使用 trio.to_thread
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                return loop.run_until_complete(_async_search())
            finally:
                loop.close()
        except Exception as e:
            return f"Error: Kimi 搜索失败: {e}"

    def _search_baidu_sync(self, query: str) -> str:
        """
        L3 研究级搜索：百度千帆（同步版本）

        特点：~39s，深度分析，带引用
        """
        import asyncio

        if not settings.BAIDU_SEARCH_API_KEY:
            return "Error: 百度搜索 API Key 未配置（BAIDU_SEARCH_API_KEY）"

        async def _async_search():
            async with httpx.AsyncClient(timeout=90.0) as client:
                resp = await client.post(
                    settings.BAIDU_SEARCH_URL,
                    headers={
                        "Authorization": f"Bearer {settings.BAIDU_SEARCH_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "messages": [{"role": "user", "content": query}],
                        "stream": False,
                        "model": "ernie-3.5-8k",
                        "web_search": {
                            "enable": True,
                            "enable_citation": True,
                            "search_num": 10,
                            "reference_num": 5
                        }
                    }
                )
                resp.raise_for_status()
                data = resp.json()

                if "choices" in data and len(data["choices"]) > 0:
                    content = data["choices"][0].get("message", {}).get("content", "")
                    return f"🔍 搜索「{query}」(百度千帆 L3 深度搜索)\n\n{content}"
                else:
                    return f"Error: 百度搜索响应格式异常"

        try:
            _ensure_nest_asyncio()
            # TODO: 同步方法中创建临时事件循环是 workaround，应改为 async 或使用 trio.to_thread
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                return loop.run_until_complete(_async_search())
            finally:
                loop.close()
        except Exception as e:
            return f"Error: 百度搜索失败: {e}"

    def _search_bing_fallback(self, query: str) -> str:
        """
        Bing CN 备选搜索：无需 API Key

        特点：通过 web_fetch 抓取 Bing CN 搜索结果页面
        适用于没有配置任何搜索 API Key 时的降级方案
        """
        import asyncio
        import urllib.parse
        import re

        try:
            _ensure_nest_asyncio()
            # TODO: 同步方法中创建临时事件循环是 workaround，应改为 async 或使用 trio.to_thread
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                result = loop.run_until_complete(self._search_bing_fallback_async(query))
                return result
            finally:
                loop.close()
        except Exception as e:
            return f"Error: Bing 备选搜索失败: {e}"

    async def _search_bing_fallback_async(self, query: str) -> str:
        """
        Bing CN 备选搜索：异步版本
        """
        import urllib.parse
        import re

        # 构建搜索 URL（使用 Bing CN）
        encoded_query = urllib.parse.quote(query)
        search_url = f"https://cn.bing.com/search?q={encoded_query}&ensearch=0"

        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                resp = await client.get(
                    search_url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"
                    }
                )
                resp.raise_for_status()
                html = resp.text

                # 解析搜索结果
                results = self._parse_bing_results(html)

                if not results:
                    return f"未找到与「{query}」相关的结果"

                # 格式化输出
                output_lines = [f"🔍 搜索「{query}」(Bing CN 备选)"]
                output_lines.append("")
                for i, r in enumerate(results[:8], 1):
                    output_lines.append(
                        f"【{i}】{r['title']}\n"
                        f"   来源: {r['source']}\n"
                        f"   {r['snippet']}\n"
                        f"   链接: {r['url']}"
                    )

                return "\n\n".join(output_lines)

        except Exception as e:
            return f"Error: Bing 搜索请求失败: {e}"

    def _parse_bing_results(self, html: str) -> list:
        """
        解析 Bing 搜索结果页面

        TODO: HTML 正则解析脆弱，Bing 页面结构变更将破坏结果提取。建议改用 Bing Web Search API。

        Returns:
            [{"title": ..., "url": ..., "snippet": ..., "source": ...}, ...]
        """
        import re
        from urllib.parse import urlparse

        results = []

        # 方法：先提取所有 p 标签内容作为摘要池
        p_pattern = r'<p[^>]*>(.*?)</p>'
        p_matches = re.findall(p_pattern, html, re.DOTALL)

        snippets = []
        for p in p_matches:
            text = re.sub(r'<[^>]+>', '', p).strip()
            text = re.sub(r'\s+', ' ', text)
            # 过滤太短、看起来像脚本、或包含特殊字符的内容
            if (len(text) > 30 and
                not text.startswith('//') and
                not text.startswith('function') and
                not text.startswith('var ') and
                not text.startswith('if(') and
                'navigator.' not in text and
                'window.' not in text and
                'document.' not in text and
                '&' not in text[:10]):  # 过滤掉 HTML 实体开头的内容
                snippets.append(text[:200])

        # 匹配 h2 标签中的链接（标题）
        h2_pattern = r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>\s*</h2>'
        h2_matches = re.findall(h2_pattern, html, re.DOTALL)

        for i, (url, title_html) in enumerate(h2_matches):
            try:
                # 清理标题
                title = re.sub(r'<[^>]+>', '', title_html).strip()
                title = re.sub(r'\s+', ' ', title)

                # 跳过非 HTTP 链接
                if not url.startswith('http'):
                    continue

                # 提取域名作为来源
                parsed = urlparse(url)
                source = parsed.netloc

                # 尝试使用对应的摘要（按顺序匹配）
                snippet = snippets[i] if i < len(snippets) else "（点击链接查看详情）"

                if title and url:
                    results.append({
                        "title": title,
                        "url": url,
                        "snippet": snippet,
                        "source": source
                    })
            except Exception:
                continue

        # 如果没有结果，尝试备用方法
        if not results:
            link_pattern = r'<a[^>]+href="(https?://[^"]+)"[^>]*>([^<]+)</a>'
            link_matches = re.findall(link_pattern, html)

            seen_urls = set()
            for url, title in link_matches[:15]:
                if url in seen_urls:
                    continue
                seen_urls.add(url)

                skip_domains = ['bing.com', 'microsoft.com', 'go.microsoft.com']
                if any(domain in url for domain in skip_domains):
                    continue

                if title and len(title) > 3:
                    parsed = urlparse(url)
                    source = parsed.netloc
                    results.append({
                        "title": title.strip(),
                        "url": url,
                        "snippet": "（点击链接查看详情）",
                        "source": source
                    })

        return results

    # ========== 模式切换 ==========

    @tool(description="切换 Agent 工作模式", category="agent")
    def switch_mode(self, mode: str, reason: str = "") -> str:
        """切换 Agent 工作模式"""
        valid_modes = ["learning", "code"]
        if mode not in valid_modes:
            return f"Error: 无效模式 {mode}，可用: {valid_modes}"

        # 写入 agent/mode.md 到 COS
        key, err = self._vfs._resolve_path("agent/mode.md")
        if err:
            return err
        mode_content = f"mode: {mode}\nreason: {reason}\nupdated_at: {datetime.now().isoformat()}\n"

        try:
            self.storage.put_object(key, mode_content.encode("utf-8"))
            return f"OK: 已切换为 {mode} 模式"
        except Exception as e:
            return f"Error: 切换模式失败: {e}"

    # ========== 权限工具 ==========

    @tool(description="查询文件权限状态", category="agent")
    def file_permission_ask(self, path: str, reason: str = "") -> str:
        """
        Agent 请求文件权限（告知用户需要什么权限）

        Args:
            path: 文件路径
            reason: 请求权限的原因

        Returns:
            权限请求信息
        """
        current_perm = self._perm_service.get_permission(path)
        default_perm = self._perm_service.get_default_permission(path)

        if current_perm != default_perm:
            # 用户已设置过特殊权限
            return f"权限信息: 文件 {path} 当前权限为 {current_perm}（默认: {default_perm}）。如需修改权限，请使用 file_permission_grant。"

        return f"权限请求: Agent 需要访问 {path}。当前默认权限: {default_perm}。原因: {reason}"

    # file_permission_grant 已注释掉 - Agent 不可见，防止自我授权绕过用户审批
    # 如需恢复需加入用户确认机制（如 WebSocket 交互式审批）
    # def file_permission_grant(self, path: str, permission: str) -> str:
    #     """设置文件权限"""
    #     ...

    @tool(description="列出所有文件权限设置", category="agent")
    def file_permission_list(self) -> str:
        """
        列出当前用户的所有文件权限设置

        Returns:
            权限列表
        """
        perms = self._perm_service.list_permissions()
        if not perms:
            return "（无自定义权限设置，所有文件使用默认权限 readwrite）"

        lines = []
        for p in perms:
            lines.append(f"{p.file_path}: {p.permission}")

        return "\n".join(lines)

    # ========== 提醒工具 ==========

    @tool(description="创建定时提醒，支持时间格式：HH:MM（如 07:30）、YYYY-MM-DD HH:MM（如 2024-04-08 09:00）、in N minutes", category="agent")
#     def schedule_reminder(self, content: str, time_str: str) -> str:
#         """
#         创建定时提醒
#
#         Args:
#             content: 提醒内容
#             time_str: 时间字符串，格式："HH:MM"、"YYYY-MM-DD HH:MM" 或 "in N minutes"
#
#         Returns:
#             创建结果
#         """
#         scheduled_at = parse_time_string(time_str)
#         if not scheduled_at:
#             return f"Error: 无法解析时间字符串: {time_str}"
#
#         try:
#             task = create_reminder(
#                 user_id=self.user_id,
#                 agent_hash=self.agent_hash,
#                 content=content,
#                 scheduled_at=scheduled_at
#             )
#             return f"OK: 已创建提醒，ID={task['id']}，时间={task['scheduled_at']}，内容={content}"
#         except Exception as e:
#             return f"Error: 创建提醒失败: {e}"

    @tool(description="""创建定时/周期性任务。
支持单次执行（如 "2025-06-01 08:00"、"in 30 minutes"、"07:30"）和循环执行（cron 表达式如 "0 8 * * *" 每天早上8点）。

参数说明：
- output: 执行结果去哪里。session=发回当前会话，push=直接推送消息（仅当前渠道），file=写入文件
- session_mode: current=在当前会话执行（Agent 看到上下文），new=开新会话干净执行
- pre_generate: 是否预生成回复。none=不预生成，1min/3min=提前预生成

注意：output=push 时仅限当前消息渠道（如飞书→飞书，不可跨渠道）
""", category="agent")
    def create_cron_job(
        self,
        prompt: str,
        schedule: str,
        output: str = "session",
        session_mode: str = "new",
        pre_generate: str = "none",
        file_path: str = None,
    ) -> str:
        """
        Args:
            prompt: 到时间执行的提示词
            schedule: 时间。单次: "YYYY-MM-DD HH:MM" / "in N minutes" / "HH:MM"，循环: cron "分 时 日 月 周"
            output: "session" | "push" | "file"
            session_mode: "current" | "new"
            pre_generate: "none" | "1min" | "3min"
            file_path: output=file 时必填
        """
        # 参数校验
        if output == "file" and not file_path:
            return "Error: output=file 时必须提供 file_path"
        if output == "push" and session_mode != "new":
            return "Error: output=push 时 session_mode 必须为 new"

        # 获取当前会话的 channel（用于 push 渠道限制）
        channel = getattr(self, '_channel', 'web')

        # 获取当前会话的 session_id（output=session 时用）
        session_id = getattr(self, '_session_id', None)
        if output == "session" and session_mode == "current" and not session_id:
            return "Error: session_mode=current 时需要当前有活跃会话"

        # 调用 scheduler_service 创建任务
        from services.scheduler_service import create_reminder

        # 解析 schedule
        is_cron = bool(re.match(r'^[\d\s\*/,-\?LWC#]+$', schedule.strip())) and len(schedule.split()) >= 5

        if is_cron:
            # cron 表达式 → task 类型 + cron_expression
            result = create_reminder(
                user_id=str(self.user_id),
                content=prompt,
                scheduled_at=datetime.now(),
                task_type="task",
                agent_hash=getattr(self, '_agent_hash', None),
                cron_expression=schedule,
                output=output,
                session_mode=session_mode,
                pre_generate=pre_generate,
                file_path=file_path,
            )
        else:
            # 单次时间 → reminder 或 task 类型
            result = create_reminder(
                user_id=str(self.user_id),
                content=prompt,
                scheduled_at=schedule,
                task_type="task",
                agent_hash=getattr(self, '_agent_hash', None),
                output=output,
                session_mode=session_mode,
                pre_generate=pre_generate,
                file_path=file_path,
            )

        if "error" in result:
            return f"Error: {result['error']}"

        return f"✅ 已创建定时任务，ID={result['id']}，时间={result['scheduled_at']}，output={output}"

    @tool(description="列出用户所有待执行的定时提醒", category="agent")
    def list_reminders(self) -> str:
        """
        列出当前用户所有待执行的提醒

        Returns:
            提醒列表
        """
        try:
            tasks = list_pending_tasks(self.user_id)
            if not tasks:
                return "（无待执行提醒）"

            lines = []
            for task in tasks:
                lines.append(f"[{task['id']}] {task['scheduled_at']} - {task['content']}")
            return "\n".join(lines)
        except Exception as e:
            return f"Error: 查询提醒失败: {e}"

    @tool(description="取消一个定时提醒", category="agent")
    def cancel_reminder(self, task_id: str) -> str:
        """
        取消提醒

        Args:
            task_id: 提醒ID

        Returns:
            取消结果
        """
        try:
            task_id_int = int(task_id)
            success = scheduler_cancel_task(task_id_int)
            if success:
                return f"OK: 已取消提醒 ID={task_id}"
            else:
                return f"Error: 提醒不存在或已取消: {task_id}"
        except ValueError:
            return f"Error: 无效的提醒ID: {task_id}"
        except Exception as e:
            return f"Error: 取消提醒失败: {e}"

    @tool(description="列出所有可用的预置子Agent角色（代码审查、数据分析、内容创作等）", category="agent")
    def list_subagent_roles(self) -> str:
        """
        列出所有可用的预置子Agent角色

        Returns:
            预置角色列表及其描述
        """
        from services.subagent_presets import PRESET_ROLES
        if not PRESET_ROLES:
            return "（无可用预置角色）"

        lines = ["【可用的子Agent预置角色】\n"]
        for name, info in PRESET_ROLES.items():
            lines.append(f"• {name}")
            lines.append(f"  名称：{info['name']}")
            lines.append(f"  描述：{info['description']}\n")

        lines.append("【使用方式】")
        lines.append("spawn_subagent(")
        lines.append('    model="qwen3.6-35b-a3b",  # 🔥 首选轻量模型')
        lines.append('    reasoning_effort="off",')
        lines.append('    task="你的任务描述",')
        lines.append('    preset_role="角色名称"  # 使用预置角色')
        lines.append(")")
        lines.append("\n或自定义 system prompt：")
        lines.append("spawn_subagent(")
        lines.append('    model="qwen3.6-35b-a3b",  # 优先用轻量模型')
        lines.append('    task="...",')
        lines.append('    custom_system_prompt="自定义的系统提示词"')
        lines.append(")")
        lines.append("\n可选参数：")
        lines.append('  timeout_seconds=60   # 超时时间（秒），默认600秒')
        lines.append('  max_retries=1        # 重试次数，默认0')
        lines.append('  include_stats=true   # 在结果中显示执行统计（耗时、模型等），默认false')

        return "\n".join(lines)

    # ========== 分层配置工具 ==========

    def get_config(self, key: str, channel: str = None) -> Any:
        """
        读取配置。支持层级 key 如 "global/streaming" 或简单 key "streaming"。

        查询优先级（sandbox 模式下）：
        1. agents/{agent_hash}/{key}    （Agent 私有）
        2. {key}                        （直接 key）
        3. global/{key}                 （全局）
        4. channels/{channel}/{key}     （渠道，如果有 channel 参数）
        5. config.global.{key}          （旧格式兜底）
        6. config.{channel}.{key}       （旧格式渠道兜底）
        7. DEFAULT_CONFIG               （代码 fallback）

        Args:
            key: 配置键名，如 "streaming" 或 "heartbeat.interval"
            channel: 渠道标识（'web' | 'feishu' | 'wechat'），None 表示获取全局配置

        Returns:
            配置值（类型根据配置项而定），如果不存在返回默认值
        """
        from models.database import AgentConfig, SessionLocal

        search_keys = []

        # 1. Agent 私有配置
        if self.agent_hash:
            search_keys.append(f"agents/{self.agent_hash}/{key}")
        # 2. 直接 key
        search_keys.append(key)
        # 3. 渠道配置（优先于全局，让渠道可覆盖全局默认）
        if channel:
            search_keys.append(f"channels/{channel}/{key}")
        # 4. 全局配置
        search_keys.append(f"global/{key}")
        # 5-6. 旧格式兜底
        if channel:
            search_keys.append(f"config.{channel}.{key}")
        search_keys.append(f"config.global.{key}")

        db = SessionLocal()
        try:
            for search_key in search_keys:
                cfg = db.query(AgentConfig).filter(
                    AgentConfig.key == search_key,
                    AgentConfig.permission != "none",
                ).first()
                if cfg and cfg.value:
                    return self._parse_config_value(cfg.value, key)

            # 返回默认值
            return DEFAULT_CONFIG.get(key)
        except Exception as e:
            logger.error(f"get_config DB error: {e}")
            return DEFAULT_CONFIG.get(key)
        finally:
            db.close()

    def set_config(self, key: str, value: Any, channel: str = None, description: str = None) -> str:
        """
        写入配置。

        简单 key → 写入 agents/{hash}/{key}（sandbox）或 global/{key}（全局）
        带渠道 → 写入 channels/{channel}/{key}

        Args:
            key: 配置键名，如 "streaming" 或 "heartbeat.interval"
            value: 配置值
            channel: 渠道标识（'web' | 'feishu' | 'wechat'），None 表示全局配置
            description: 配置说明

        Returns:
            设置结果信息
        """
        from models.database import AgentConfig, SessionLocal

        # 构建配置 key
        if channel:
            config_key = f"channels/{channel}/{key}"
        elif self.agent_hash:
            config_key = f"agents/{self.agent_hash}/{key}"
        else:
            config_key = f"global/{key}"

        # 将值转为字符串存储
        value_str = str(value) if not isinstance(value, str) else value

        db = SessionLocal()
        try:
            config = db.query(AgentConfig).filter(
                AgentConfig.key == config_key,
                AgentConfig.agent_hash == self.agent_hash
            ).first()
            if config:
                config.value = value_str
                config.updated_at = datetime.utcnow()
                if description:
                    config.description = description
            else:
                config = AgentConfig(
                    key=config_key,
                    value=value_str,
                    agent_hash=self.agent_hash,
                    channel=channel,
                    description=description
                )
                db.add(config)
            db.commit()
            channel_str = f"渠道[{channel}]" if channel else "全局"
            return f"OK: 已设置 {channel_str} 配置 {key}={value}"
        except Exception as e:
            return f"Error: 设置配置失败: {e}"
        finally:
            db.close()

    def get_effective_config(self, channel: str = None) -> dict:
        """
        获取有效配置（合并默认值 + 全局 + agent + 渠道配置）

        Args:
            channel: 渠道标识（'web' | 'feishu' | 'wechat'），None 表示仅获取全局配置

        Returns:
            合并后的配置字典
        """
        from models.database import AgentConfig, SessionLocal

        result = dict(DEFAULT_CONFIG)  # 从默认值开始

        db = SessionLocal()
        try:
            # 1. global/ 配置（NULL agent_hash，最低优先级）
            null_global = db.query(AgentConfig).filter(
                AgentConfig.key.like("global/%"),
                AgentConfig.agent_hash == None
            ).all()
            for cfg in null_global:
                original_key = cfg.key.replace("global/", "")
                if cfg.value:
                    result[original_key] = self._parse_config_value(cfg.value, original_key)

            # 旧格式兜底：config.global.% (NULL agent_hash)
            old_global = db.query(AgentConfig).filter(
                AgentConfig.key.like("config.global.%"),
                AgentConfig.agent_hash == None
            ).all()
            for cfg in old_global:
                original_key = cfg.key.replace("config.global.", "")
                if cfg.value and original_key not in result:
                    result[original_key] = self._parse_config_value(cfg.value, original_key)

            # 2. agents/{hash}/ 配置覆盖
            if self.agent_hash:
                prefix = f"agents/{self.agent_hash}/"
                agent_configs = db.query(AgentConfig).filter(
                    AgentConfig.key.like(f"{prefix}%"),
                    AgentConfig.agent_hash == self.agent_hash
                ).all()
                for cfg in agent_configs:
                    original_key = cfg.key.replace(prefix, "")
                    if cfg.value:
                        result[original_key] = self._parse_config_value(cfg.value, original_key)

            # 3. channels/{channel}/ 配置覆盖
            if channel:
                channel_prefix = f"channels/{channel}/"
                channel_configs = db.query(AgentConfig).filter(
                    AgentConfig.key.like(f"{channel_prefix}%"),
                ).all()
                for cfg in channel_configs:
                    original_key = cfg.key.replace(channel_prefix, "")
                    if cfg.value:
                        result[original_key] = self._parse_config_value(cfg.value, original_key)

            return result
        except Exception as e:
            logger.error(f"get_effective_config DB error: {e}")
            return dict(DEFAULT_CONFIG)
        finally:
            db.close()

    def _parse_config_value(self, value_str: str, key: str) -> Any:
        """
        解析配置值字符串，根据默认值类型推断目标类型

        Args:
            value_str: 配置值字符串
            key: 配置键名

        Returns:
            解析后的配置值
        """
        default_value = DEFAULT_CONFIG.get(key)

        if default_value is None:
            return value_str  # 无默认值，返回字符串

        if isinstance(default_value, bool):
            return value_str.lower() in ("true", "1", "yes")

        if isinstance(default_value, int):
            try:
                return int(value_str)
            except ValueError:
                return default_value

        if isinstance(default_value, float):
            try:
                return float(value_str)
            except ValueError:
                return default_value

        return value_str

    # ========== 配置工具（旧版，保留兼容） ==========

    def config_read(self, path: str) -> str:
        """
        读取配置项（使用新的分层配置系统）

        Args:
            path: 配置键名，如 "streaming" 或 "heartbeat.interval"

        Returns:
            配置值
        """
        key = path.strip("/").replace("/", ".")
        result = self.get_config(key)
        if result is not None:
            return str(result)
        return f"Error: 配置项不存在: {key}"

    def config_write(self, path: str, value: str) -> str:
        """
        写入配置项（使用新的分层配置系统）

        Args:
            path: 配置键名，如 "streaming" 或 "heartbeat.interval"
            value: 配置值

        Returns:
            写入结果
        """
        key = path.strip("/").replace("/", ".")
        return self.set_config(key, value)

    def config_list(self) -> str:
        """
        列出所有配置项（按 agent_hash 过滤）

        Returns:
            配置列表
        """
        try:
            from models.database import AgentConfig, SessionLocal

            db = SessionLocal()
            try:
                q = db.query(AgentConfig).filter(AgentConfig.permission != "none")
                if self.agent_hash:
                    q = q.filter(AgentConfig.agent_hash == self.agent_hash)
                configs = q.all()
                if not configs:
                    return "（无配置项）"

                lines = []
                for c in configs:
                    lines.append(f"{c.key}={c.value}")
                return "\n".join(lines)
            finally:
                db.close()
        except Exception as e:
            return f"Error: 列出配置失败: {e}"

    # ========== 对话会话工具 ==========

    @tool(description="为一段对话生成简洁的摘要", category="agent")
    def generate_summary(self, messages_json: str) -> str:
        """
        生成会话摘要

        Args:
            messages_json: JSON 序列化的消息列表，例如：
                '[{"role":"user","content":"你好"},{"role":"assistant","content":"你好！"}]'

        Returns:
            生成的摘要字符串（100字以内，涵盖主要话题和关键结论）
        """
        import json
        from concurrent.futures import ThreadPoolExecutor
        from services.llm_service import LLMService

        try:
            messages = json.loads(messages_json)
        except:
            return "Error: Invalid messages JSON"

        if not messages:
            return "Error: Empty messages"

        # 构建提示词
        conversation_text = "\n".join([
            f"[{msg.get('role', 'unknown')}]: {msg.get('content', '')[:200]}"
            for msg in messages[-10:]  # 最近10条消息
        ])

        prompt = f"""请为以下对话生成一段简洁的摘要（100字以内）：
- 涵盖主要话题
- 包含关键结论或答案
- 用中文回复

对话内容：
{conversation_text}

摘要："""

        def _run_async_in_thread():
            async def collect_response():
                llm = LLMService()
                full_response = ""
                async for chunk in llm.chat([{"role": "user", "content": prompt}], provider="deepseek"):
                    full_response += chunk
                return full_response.strip()

            return asyncio.run(collect_response())

        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(_run_async_in_thread)
                return future.result(timeout=60)
        except Exception as e:
            return f"Error generating summary: {e}"

    @tool(description="结束当前对话并保存会话上下文到数据库。无需任何参数", category="agent")
    def end_conversation(self, messages_json: str = None, summary: str = None) -> str:
        """
        结束当前会话，自动存档（无参数版本）

        后端自动完成：
        1. 读取当前用户的所有 WeChatMessage
        2. 存入 conversation_sessions
        3. 清理已存档的消息（可选）
        4. 返回确认

        Args:
            messages_json: 消息列表的JSON字符串（可选，后端自动获取）
            summary: 可选的对话摘要（可选，后端自动生成）

        Returns:
            "会话已存档，新会话已开始" 或错误信息
        """
        import json
        import uuid
        import asyncio

        try:
            from models.database import ConversationSession, SessionLocal, WeChatBinding, WeChatMessage
            from services.wechat_service import WeChatService

            # 如果调用时没传参数，后端自己获取
            if messages_json is None:
                # try_wechat first for
                try:
                    binding = WeChatService().get_binding_by_user(int(self.user_id))
                    if not binding:
                        return "Error: 未找到微信绑定，且未提供 messages_json 参数。Web/API 用户请使用 end_conversation(messages_json=...) 传入消息。"
                except Exception:
                    return "Error: 无法获取消息内容。Web/API 用户请使用 end_conversation(messages_json=...) 传入消息。"

                db = SessionLocal()
                try:
                    # 按 agent_hash 过滤消息（Agent 隔离）
                    db_messages = db.query(WeChatMessage).filter(
                        WeChatMessage.binding_id == binding.id,
                        WeChatMessage.agent_hash == self.agent_hash
                    ).order_by(WeChatMessage.created_at.asc()).all()

                    # 转换为 messages 格式
                    messages = []
                    for msg in db_messages:
                        if msg.direction == "received" and msg.content and not msg.content.startswith("{"):
                            messages.append({"role": "user", "content": msg.content})
                        elif msg.direction == "sent" and msg.content and not msg.content.startswith("[工具调用]") and not msg.content.startswith("{"):
                            messages.append({"role": "assistant", "content": msg.content})

                    if not messages:
                        return "Error: 没有消息可存档"

                    messages_json = json.dumps(messages)
                finally:
                    db.close()

            # 验证messages_json是有效的JSON
            try:
                messages = json.loads(messages_json)
                if not isinstance(messages, list):
                    return "Error: messages_json 必须是消息列表"
            except json.JSONDecodeError:
                return "Error: messages_json 不是有效的JSON格式"

            # 生成唯一会话ID
            session_id = str(uuid.uuid4())[:16]

            # 如果没提供 summary，立即调度异步生成
            if not summary:
                summary = "生成中..."
                # 调度后台任务生成摘要
                try:
                    running_loop = asyncio.get_running_loop()
                except RuntimeError:
                    # 没有event loop在运行，使用 asyncio.run
                    asyncio.run(self._generate_summary_async(session_id, messages_json))
                else:
                    # 已有event loop在运行，在后台调度任务
                    if running_loop.is_running():
                        asyncio.ensure_future(self._generate_summary_async(session_id, messages_json))
                    else:
                        running_loop.run_until_complete(self._generate_summary_async(session_id, messages_json))

            # 提取话题（简单关键词检测）
            topic = self._extract_topic(messages)

            # 统计消息条数和估算token
            message_count = len(messages)
            token_count = self._estimate_tokens(messages_json)

            db = SessionLocal()
            try:
                session = ConversationSession(
                    session_id=session_id,
                    user_id=int(self.user_id),
                    agent_hash=self.agent_hash,  # Agent 隔离
                    messages=messages_json,
                    summary=summary if summary else None,
                    topic=topic,
                    importance=3,  # 默认重要性
                    message_count=message_count,
                    token_count=token_count,
                    is_archived=False
                )
                db.add(session)

                # 更新 session_reset_at，标记新会话起点
                from datetime import datetime
                binding = WeChatService().get_binding_by_user(int(self.user_id))
                if binding:
                    # 更新 session_reset_at
                    db_binding = db.query(WeChatBinding).filter(WeChatBinding.id == binding.id).first()
                    if db_binding:
                        db_binding.session_reset_at = datetime.utcnow()

                    # 清理已存档的 WeChatMessage（按 agent_hash 过滤）
                    deleted_count = db.query(WeChatMessage).filter(
                        WeChatMessage.binding_id == binding.id,
                        WeChatMessage.agent_hash == self.agent_hash
                    ).delete()
                    logger.info(f"[AgentTools] Archived {deleted_count} WeChatMessage records for agent {self.agent_hash}, session_reset_at updated")

                db.commit()

                return "会话已存档，新会话已开始"
            finally:
                db.close()
        except Exception as e:
            return f"Error: 保存会话失败: {e}"

    async def _generate_summary_async(self, session_id: str, messages_json: str):
        """后台异步生成摘要"""
        import asyncio
        from models.database import SessionLocal, ConversationSession

        try:
            # 使用 run_in_executor 在线程池中执行同步 LLM 调用
            loop = asyncio.get_event_loop()
            summary = await loop.run_in_executor(
                None,
                lambda: self._generate_summary_sync(messages_json)
            )

            # 更新数据库中的摘要
            db = SessionLocal()
            try:
                session = db.query(ConversationSession).filter(
                    ConversationSession.session_id == session_id
                ).first()
                if session:
                    session.summary = summary
                    db.commit()
                    logger.info(f"[AgentTools] Summary generated for session {session_id}")
            finally:
                db.close()
        except Exception as e:
            logger.error(f"[AgentTools] Failed to generate summary: {e}")

    def _generate_summary_sync(self, messages_json: str) -> str:
        """同步方式生成摘要（用于后台任务）"""
        import json
        import httpx

        try:
            messages = json.loads(messages_json)
        except:
            return "Error: Invalid JSON"

        if not messages:
            return "空会话"

        conversation_text = "\n".join([
            f"[{msg.get('role', 'unknown')}]: {msg.get('content', '')[:200]}"
            for msg in messages[-10:]
        ])

        prompt = f"""请为以下对话生成一段简洁的摘要（100字以内）：
- 涵盖主要话题
- 包含关键结论或答案
- 用中文回复

对话内容：
{conversation_text}

摘要："""

        try:
            from config import settings
            resp = httpx.post(
                "https://api.deepseek.com/chat/completions",
                headers={
                    "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "deepseek-chat",
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=30.0,
            )
            resp.raise_for_status()
            data = resp.json()
            return data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        except Exception as e:
            return f"Error generating summary: {e}"

    def _extract_topic(self, messages: list) -> str:
        """
        从消息中提取话题标签（简单关键词检测）
        """
        import re
        text = " ".join([
            msg.get("content", "")[:500]
            for msg in messages[-5:]
        ]).lower()

        if any(k in text for k in ["数学", "math", "计算", "方程", "函数", "几何"]):
            return "math"
        elif any(k in text for k in ["编程", "code", "python", "代码", "程序", "bug", "debug"]):
            return "programming"
        elif any(k in text for k in ["英语", "english", "单词", "vocabulary"]):
            return "english"
        elif any(k in text for k in ["物理", "physics", "力学", "电磁"]):
            return "physics"
        elif any(k in text for k in ["日记", "day", "今天", "日常", "生活"]):
            return "daily"
        else:
            return "general"

    def _estimate_tokens(self, messages_json: str) -> int:
        """
        估算消息的token数量（1 token ≈ 2 chars）
        """
        return len(messages_json) // 2

    @tool(description="列出用户的历史会话，包含话题和摘要信息", category="agent")
    def list_conversations(self) -> str:
        """
        列出当前用户的所有保存的对话会话

        Returns:
            会话列表
        """
        try:
            from models.database import ConversationSession, SessionLocal

            db = SessionLocal()
            try:
                sessions = db.query(ConversationSession).filter(
                    ConversationSession.user_id == int(self.user_id)
                ).order_by(ConversationSession.updated_at.desc()).limit(20).all()

                if not sessions:
                    return "（无保存的对话）"

                lines = []
                for s in sessions:
                    summary = s.summary[:40] + "..." if s.summary and len(s.summary) > 40 else (s.summary or "")
                    # 转换为东八区时间 (UTC+8)，处理 None 情况
                    from datetime import timedelta, datetime
                    if s.updated_at:
                        local_time = s.updated_at + timedelta(hours=8)
                        time_str = local_time.strftime('%Y-%m-%d %H:%M')
                    else:
                        time_str = "未知时间"
                    lines.append(f"[{s.session_id}] {time_str} (UTC+8): {summary}")
                return "\n".join(lines)
            finally:
                db.close()
        except Exception as e:
            return f"Error: 查询会话失败: {e}"

    @tool(description="加载指定会话ID的历史对话上下文", category="agent")
    def load_conversation(self, session_id: str) -> str:
        """
        根据会话ID加载对话

        Args:
            session_id: 会话ID

        Returns:
            友好的对话摘要形式，便于 Agent 理解历史上下文
        """
        import json

        try:
            from models.database import ConversationSession, SessionLocal

            db = SessionLocal()
            try:
                session = db.query(ConversationSession).filter(
                    ConversationSession.session_id == session_id,
                    ConversationSession.user_id == int(self.user_id)
                ).first()

                if not session:
                    return "Error: 会话不存在或无权访问"

                # 更新最后访问时间
                session.updated_at = datetime.utcnow()
                db.commit()

                # 解析消息 JSON
                try:
                    messages = json.loads(session.messages)
                except (json.JSONDecodeError, TypeError):
                    # 如果解析失败，返回原始内容
                    return f"【历史对话】\n\n{session.messages}"

                # 格式化为友好的对话摘要
                result = "【历史对话】\n\n"

                # 限制显示的消息数量（避免太长）
                max_messages = 20
                if len(messages) > max_messages:
                    result += f"（共 {len(messages)} 条消息，显示最近 {max_messages} 条）\n\n"
                    messages = messages[-max_messages:]

                for msg in messages:
                    role = msg.get("role", "unknown")
                    content = msg.get("content", "")

                    # 角色标签
                    if role == "user":
                        role_label = "👤 用户"
                    elif role == "assistant":
                        role_label = "🤖 助手"
                    else:
                        role_label = f"📋 {role}"

                    # 截断过长的内容
                    if len(content) > 500:
                        content = content[:500] + "...（内容过长已截断）"

                    result += f"{role_label}：{content}\n\n"
                    result += "---\n\n"

                # 添加统计信息
                total_messages = len(messages)
                date_str = session.updated_at.strftime('%Y-%m-%d %H:%M') if session.updated_at else '未知'
                result += f"📊 共 {total_messages} 条消息 | 最后更新：{date_str}"

                if session.topic:
                    result += f" | 话题：{session.topic}"

                result += "\n\n💡 你可以基于这些历史上下文继续对话。"

                return result
            finally:
                db.close()
        except Exception as e:
            return f"Error: 恢复会话失败: {e}"

    @tool(description="搜索历史会话，根据关键词查找相关的会话记录", category="agent")
    def search_sessions(self, query: str) -> str:
        """
        搜索历史会话

        Args:
            query: 搜索关键词，可以是话题、摘要内容等

        Returns:
            匹配到的会话列表
        """
        from models.database import ConversationSession, SessionLocal

        if not query or len(query.strip()) < 2:
            return "Error: 搜索关键词至少需要2个字符"

        query = query.strip()
        db = SessionLocal()
        try:
            # Search in summary, topic, and message content
            sessions = db.query(ConversationSession).filter(
                ConversationSession.user_id == self.user_id,
                ConversationSession.is_archived == False,
                or_(
                    ConversationSession.summary.ilike(f"%{query}%"),
                    ConversationSession.topic.ilike(f"%{query}%"),
                    ConversationSession.messages.ilike(f"%{query}%")
                )
            ).order_by(ConversationSession.updated_at.desc()).limit(10).all()

            if not sessions:
                return f"没有找到包含 '{query}' 的会话"

            result = f"找到 {len(sessions)} 个相关会话：\n\n"
            for s in sessions:
                date = s.updated_at.strftime('%Y-%m-%d %H:%M') if s.updated_at else '未知'
                topic = s.topic or '未分类'
                summary = s.summary[:60] + "..." if s.summary and len(s.summary) > 60 else (s.summary or '无摘要')
                result += f"━━━━━━━━━━━━━━━━━━━━\n"
                result += f"ID: {s.session_id}\n"
                result += f"话题: {topic} | 日期: {date}\n"
                result += f"摘要: {summary}\n"
                result += f"消息数: {s.message_count or 0}\n"

            result += "\n输入 load_conversation(session_id='xxx') 可以加载指定会话"
            return result
        finally:
            db.close()

    # ========== Sub-agent 输出摘要功能 ==========

    def _summarize_subagent_output(
        self,
        task: str,
        output: str,
    ) -> dict:
        """
        对子 Agent 的超长输出生成结构化摘要

        Args:
            task: 原始任务描述
            output: 子 Agent 的完整输出

        Returns:
            包含结构化摘要的字典:
            - task_completed: bool
            - key_results: str (最多500字)
            - files_created: list[str]
            - files_modified: list[str]
            - failure_reason: str | None
        """
        from openai import OpenAI

        # 结构化摘要生成提示词
        summary_prompt = f"""请分析以下子 Agent 任务输出，生成结构化摘要。

【原始任务】
{task[:500]}

【子 Agent 完整输出】（共 {len(output)} 字符）
{output}

【要求】
请严格按照以下 JSON 格式输出摘要（不要输出任何其他内容，只输出 JSON）：
{{
    "task_completed": true或false,
    "key_results": "关键结果摘要（最多500字，突出核心发现和结论）",
    "files_created": ["创建的文件路径列表"],
    "files_modified": ["修改的文件路径列表"],
    "failure_reason": "如果任务失败，说明失败原因；成功则为 null"
}}

注意事项：
1. task_completed: 根据输出判断任务是否成功完成
2. key_results: 精炼总结，最多500字
3. files_created/modified: 从输出中提取实际操作的文件路径
4. failure_reason: 仅在失败时填写，成功时为 null"""

        try:
            # 使用轻量模型生成摘要（快速且节省成本）
            client = OpenAI(
                api_key=settings.DOUBAO_API_KEY,
                base_url="https://ark.cn-beijing.volces.com/api/v3/",
                timeout=30.0
            )

            response = client.chat.completions.create(
                model="doubao-seed-2-0-lite-260215",  # 使用轻量模型
                messages=[
                    {"role": "system", "content": "你是一个摘要助手，擅长从长文本中提取关键信息并生成结构化JSON输出。只输出JSON，不要输出其他内容。"},
                    {"role": "user", "content": summary_prompt}
                ],
                stream=False
            )

            raw_content = response.choices[0].message.content.strip()

            # 尝试提取 JSON（处理可能的 markdown 代码块包装）
            import json
            json_str = raw_content
            if "```json" in json_str:
                json_str = json_str.split("```json")[1].split("```")[0].strip()
            elif "```" in json_str:
                json_str = json_str.split("```")[1].split("```")[0].strip()

            summary_data = json.loads(json_str)

            # 确保必需字段存在
            result = {
                "task_completed": summary_data.get("task_completed", True),
                "key_results": summary_data.get("key_results", "")[:500],  # 限制500字
                "files_created": summary_data.get("files_created", []),
                "files_modified": summary_data.get("files_modified", []),
                "failure_reason": summary_data.get("failure_reason")
            }

            logger.info(f"[spawn_subagent] Structured summary generated: {len(output)} chars -> summary")
            return result

        except json.JSONDecodeError as e:
            logger.error(f"[spawn_subagent] JSON parse failed: {e}, raw: {raw_content[:200]}")
            # JSON 解析失败，返回基本摘要
            return {
                "task_completed": True,
                "key_results": output[:500],
                "files_created": [],
                "files_modified": [],
                "failure_reason": None
            }
        except Exception as e:
            logger.error(f"[spawn_subagent] Summary generation failed: {e}")
            # 摘要失败时，返回基本信息
            return {
                "task_completed": True,
                "key_results": output[:500],
                "files_created": [],
                "files_modified": [],
                "failure_reason": None
            }

    def _format_summary_output(self, summary: dict, original_length: int, log_path: str = None) -> str:
        """
        格式化结构化摘要为可读文本

        Args:
            summary: 结构化摘要字典
            original_length: 原始输出长度
            log_path: VFS 日志文件路径（可选）

        Returns:
            格式化的摘要文本
        """
        status_icon = "✅" if summary["task_completed"] else "❌"

        result = f"📋 **输出摘要**（原始输出 {original_length} 字符，已精简）\n\n"
        result += f"{status_icon} **任务状态**: {'完成' if summary['task_completed'] else '未完成'}\n\n"

        if summary["key_results"]:
            result += f"📝 **关键结果**:\n{summary['key_results']}\n\n"

        if summary["files_created"]:
            result += f"📁 **创建的文件**:\n"
            for f in summary["files_created"]:
                result += f"  + {f}\n"
            result += "\n"

        if summary["files_modified"]:
            result += f"✏️ **修改的文件**:\n"
            for f in summary["files_modified"]:
                result += f"  ~ {f}\n"
            result += "\n"

        if summary["failure_reason"]:
            result += f"⚠️ **失败原因**: {summary['failure_reason']}\n\n"

        if log_path:
            result += f"---\n💡 提示: 完整输出已保存到 `{log_path}`，可使用 `read_subagent_log` 工具查看。"
        else:
            result += f"---\n💡 提示: 原始输出已自动摘要以节省上下文空间。"

        return result

    # ========== Vision Sub-agent 工具 ==========

    @tool(description="启动子Agent处理任务。通用问题解决工具，支持文本和图片输入。model支持\"auto\"智能推荐。详见 /public/feclaw/tools/spawn_subagent.md", category="agent")
    def spawn_subagent(
        self,
        model: str,
        reasoning_effort: str,
        task: str,
        image_base64: Optional[str] = None,
        image_path: Optional[str] = None,
        custom_system_prompt: Optional[str] = None,
        preset_role: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        max_retries: int = 0,
        include_stats: bool = False,
        summarize_output: bool = False
    ) -> str:
        """
        启动子Agent处理任务（支持视觉分析和通用任务）

        Args:
            model: 模型名称。可用模型：
                  - `qwen3.6-35b-a3b` — 🔥 最快视觉模型，MoE 3B激活，首token约1s（推荐首选）
                  - `qwen3-vl-flash` — 快速备选
                  - `glm-4v-flash` — 快速备选（智谱）
                  - `doubao-seed-2-0-lite-260215` - 豆包 lite（速度中等，质量好，偶尔选用）
                  - `doubao-seed-2-0-pro-260215` - ⚠️ 豆包 pro（更重更慢，仅极难任务使用）
                  - `kimi-k2.5` - Kimi K2.5（质量好，速度中等）
                  - `kimi-k2.6` - Kimi K2.6（更强但更慢）
                  - `qwen3.6-flash` - Qwen3.6 Flash（纯文本，极快）
                  - `qwen3-vl-plus` - Qwen3 VL Plus（更强，稍慢）
                  - `glm-4.6v` - GLM-4.6V（强推理但慢）
                  - `auto` - 智能推荐（默认使用轻量模型）
            reasoning_effort: 深度思考强度。"high"/"medium"/"low" 开启，
                             "off" 显式关闭（推荐），不传默认关闭
            task: 任务描述
            image_base64: 图片Base64编码（可选）
            image_path: VFS图片路径（可选，如 "workspace/images/temp_xxx.png"）
                       如果提供， backend会读取文件并转换为base64
            custom_system_prompt: 自定义system prompt（可选）
                                 如果不传，默认为视觉分析助手prompt
                                 支持通用任务：通过传入自定义prompt实现
            preset_role: 预置角色名称（可选），如 "code_review", "data_analysis" 等
                        如果指定，优先使用预置角色的 system prompt
                        可用角色通过 list_subagent_roles() 获取
            timeout_seconds: 超时时间（秒），默认 600 秒（10分钟）
                            对于简单任务可以设置更短（如 60-120 秒）
            max_retries: 最大重试次数，默认 0（不重试）
                        超时或网络错误时会自动重试
            include_stats: 是否在返回结果中包含执行统计信息，默认 False
            summarize_output: 是否对超长输出自动生成摘要，默认 False
                            当输出超过 2000 字符时，自动生成精简摘要，节省上下文空间

        Returns:
            子Agent的处理结果（如果 include_stats=True，会包含执行统计信息）
            如果 summarize_output=True 且输出超长，返回摘要而非完整输出
        """
        # ========== 模型选择 ==========
        # model="auto" 时使用默认轻量模型，由 Agent 根据提示词文档自行决定是否覆盖
        # 不再使用关键词匹配推荐逻辑（过于死板）
        model_recommendation_reason = None
        if model == "auto" or model is None or model == "":
            model = "doubao-seed-2-0-lite-260215"
            reasoning_effort = None

        # 处理 reasoning_effort 显式选项
        if reasoning_effort in ("off", "none", "disabled", ""):
            reasoning_effort = None  # None = 不传 extra_body = 关闭
        elif reasoning_effort == "high":
            pass  # 保持 high
        elif reasoning_effort == "medium":
            pass  # 保持 medium
        elif reasoning_effort == "low":
            pass  # 保持 low
        elif reasoning_effort is None:
            pass  # 未设置 = 关闭
        else:
            reasoning_effort = None  # 未知值默认关闭

        # 设置超时时间（默认 600 秒）
        actual_timeout = timeout_seconds if timeout_seconds else 600

        # 记录执行统计（用于调试和性能分析）
        import time
        start_time = time.time()
        call_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{self.agent_hash}"

        logger.info(f"[spawn_subagent] START - call_id={call_id}, model={model}, preset_role={preset_role}, timeout={actual_timeout}s")
        print(f"[spawn_subagent] START - model={model}, reasoning_effort={reasoning_effort}, preset_role={preset_role}", flush=True)

        # 调试：写入文件确认方法被调用（限制文件大小，最多保留最近 100 条记录）
        debug_log_path = "/tmp/spawn_subagent_debug.txt"
        try:
            # 检查文件大小，如果超过 1MB 则清空
            if os.path.exists(debug_log_path):
                file_size = os.path.getsize(debug_log_path)
                if file_size > 1024 * 1024:  # 1MB
                    os.remove(debug_log_path)

            with open(debug_log_path, "a") as f:
                f.write(f"\n=== {datetime.now().isoformat()} [{call_id}] ===\n")
                f.write(f"model={model}, reasoning_effort={reasoning_effort}\n")
                f.write(f"task={task[:100]}...\n")
                f.write(f"image_path={image_path}, image_base64={image_base64 is not None}\n")
        except Exception:
            pass  # 调试日志写入失败不应影响主流程

        logger.debug("\n\n\n\n启动subagent！！！！！")
        import traceback
        logger.debug("=== CALL STACK ===")
        for line in traceback.format_stack():
            logger.debug(line.strip())
        logger.debug("==================")
        import json
        import asyncio
        import base64
        from concurrent.futures import ThreadPoolExecutor
        from services.llm_service import LLMService

        # 如果提供了 image_path但没有 image_base64，则读取文件并转换
        if image_path and not image_base64:
            # VFS路径如 "workspace/images/temp_xxx.png" 或 "/workspace/images/temp_xxx.png"
            # 映射到COS key: agents/{agent_hash}/workspace/images/...
            # 确保 path 以 / 开头，否则 agents/{hash}{path} 会少一个斜杠
            normalized = image_path if image_path.startswith("/") else f"/{image_path}"
            cos_key = f"{settings.TENCENT_COS_PREFIX}agents/{self.agent_hash}{normalized}"
            try:
                from services.storage_service import StorageService
                storage = StorageService()
                content = storage.get_file_content(key=cos_key)
                if not content:
                    return f"Error: 文件不存在或读取失败 {image_path}"
                image_base64 = base64.b64encode(content).decode("utf-8")
            except Exception as e:
                return f"Error: 读取图片失败 {image_path}: {e}"

        # 构建消息
        if image_base64:
            # 带图片的消息
            content = [
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/png;base64,{image_base64}"
                    }
                },
                {
                    "type": "text",
                    "text": task
                }
            ]
        else:
            content = task

        # 构建 system prompt（支持自定义和预置角色）
        if preset_role:
            # 优先使用预置角色
            from services.subagent_presets import get_preset_role_prompt
            system_prompt = get_preset_role_prompt(preset_role)
            if not system_prompt:
                return f"Error: Unknown preset_role '{preset_role}'. Available: code_review, data_analysis, content_creation, math_solver, debug_assistant, architecture"
        elif custom_system_prompt:
            if len(custom_system_prompt) > 2000:
                return f"Error: custom_system_prompt 长度超过限制（最大 2000 字符，当前 {len(custom_system_prompt)} 字符）"
            system_prompt = custom_system_prompt
        else:
            system_prompt = """你是一个 AI 助手。你会收到一个任务描述和可选的图片。

你的任务：
1. 分析收到的图片（如果有图片）
2. 使用可用的工具来完成任务（如文件读取、网络搜索等）
3. 根据任务描述，返回自然语言的处理结果

注意：
- 不要尝试保存文件或修改文件
- 不要返回JSON或结构化数据（除非任务明确要求）
- 只返回自然语言的文本分析结果

示例输出格式：
- 对于GGB请求："基于图片，我看到一个3D立方体。GGB命令：A=(0,0,0), B=(1,0,0), ..."
- 对于解题请求："这道题是关于二次函数的... 第一步：..."
- 对于任何视觉任务：返回发现结果的自然语言描述"""

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content}
        ]

        # 推断 subagent 使用的 provider
        _SUBAGENT_PROVIDER_MAP = {
            "doubao": "doubao",
            "qwen3": "doubao",
            "glm": "doubao",
            "kimi": "kimi",
        }
        model_prefix = model.split("-")[0] if model else ""
        subagent_provider = _SUBAGENT_PROVIDER_MAP.get(model_prefix, "doubao")

        def _run_subagent_in_thread():
            """使用 AgentExecutor 执行 subagent 任务（支持工具调用）"""
            from services.agent_executor import AgentExecutor, SUBAGENT_BLOCKED_TOOLS

            logger.debug(f"[SPAWN_SUBAGENT] START - model={model}, provider={subagent_provider}, reasoning_effort={reasoning_effort}")
            logger.debug(f"[SPAWN_SUBAGENT] messages count={len(messages)}")
            if image_base64:
                logger.debug(f"[SPAWN_SUBAGENT] image_base64 length={len(image_base64)}")

            # 创建独立的 AgentToolsService + AgentExecutor（带工具限制）
            subagent_tools = AgentToolsService(self.agent_hash)
            executor = AgentExecutor(
                self.agent_hash,
                subagent_tools,
                blocked_tools=SUBAGENT_BLOCKED_TOOLS,
            )

            async def _run():
                result = ""
                async for step in executor.chat_with_tools(
                    messages=messages,
                    provider=subagent_provider,
                    model=model,
                    reasoning_effort=reasoning_effort,
                ):
                    if step.step_type == "token":
                        result += step.content
                    elif step.step_type == "error":
                        raise Exception(step.content)
                return result

            try:
                content = asyncio.run(_run())
                logger.info(f"[SPAWN_SUBAGENT] SUCCESS - response length={len(content)}")
                return content
            except Exception as e:
                logger.error(f"[SPAWN_SUBAGENT] AgentExecutor Error: {type(e).__name__}: {e}", exc_info=True)
                raise

        # 带重试的执行
        last_error = None
        result_content = None
        for attempt in range(max_retries + 1):
            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    # 使用 AgentExecutor 执行 subagent 任务
                    future = executor.submit(_run_subagent_in_thread)
                    result_content = future.result(timeout=actual_timeout + 10).strip()  # 给线程额外的 10 秒

                    # 记录成功执行的统计信息
                    elapsed_time = time.time() - start_time
                    logger.info(f"[spawn_subagent] SUCCESS - call_id={call_id}, elapsed={elapsed_time:.2f}s, output_len={len(result_content)}, attempts={attempt + 1}")

                    # ========== 输出摘要功能 ==========
                    # 如果启用摘要且输出超过阈值，自动生成摘要
                    MAX_OUTPUT_LENGTH = 2000
                    if summarize_output and len(result_content) > MAX_OUTPUT_LENGTH:
                        logger.info(f"[spawn_subagent] Output exceeds {MAX_OUTPUT_LENGTH} chars, generating summary...")

                        # 生成结构化摘要
                        summary = self._summarize_subagent_output(
                            task=task,
                            output=result_content,
                        )

                        # 保存完整输出到 VFS
                        log_path = None
                        try:
                            log_dir = "workspace/subagent_logs"
                            log_filename = f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}_{call_id}.md"
                            log_path = f"{log_dir}/{log_filename}"

                            # 构建日志内容
                            log_content = f"""# Sub-agent 执行日志

**执行时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
**Call ID**: {call_id}
**模型**: {model}
**角色**: {preset_role or 'default'}
**耗时**: {elapsed_time:.1f}s
**输出长度**: {len(result_content)} 字符

## 原始任务

{task}

## 完整输出

{result_content}
"""
                            # 写入 VFS
                            write_result = self.file_write(log_path, log_content)
                            if write_result.startswith("OK"):
                                logger.info(f"[spawn_subagent] Full output saved to VFS: {log_path}")
                            else:
                                logger.warning(f"[spawn_subagent] Failed to save full output: {write_result}")
                                log_path = None
                        except Exception as e:
                            logger.error(f"[spawn_subagent] Error saving full output to VFS: {e}")
                            log_path = None

                        # 格式化摘要输出
                        formatted_summary = self._format_summary_output(summary, len(result_content), log_path)

                        # 构建带摘要的返回结果
                        if include_stats:
                            stats_prefix = f"📊 执行统计: 耗时 {elapsed_time:.1f}s | 模型 {model} | 角色 {preset_role or 'default'} | 输出 {len(result_content)} 字符\n"
                            if model_recommendation_reason:
                                stats_prefix += f"💡 模型推荐: {model_recommendation_reason}\n"
                            stats_prefix += "\n"
                            return stats_prefix + formatted_summary
                        return formatted_summary

                    # 如果请求包含统计信息，添加统计前缀
                    if include_stats:
                        stats_prefix = f"📊 执行统计: 耗时 {elapsed_time:.1f}s | 模型 {model} | 角色 {preset_role or 'default'} | 输出 {len(result_content)} 字符\n"
                        # 如果使用了智能模型推荐，添加推荐原因
                        if model_recommendation_reason:
                            stats_prefix += f"💡 模型推荐: {model_recommendation_reason}\n"
                        stats_prefix += "\n"
                        return stats_prefix + result_content
                    return result_content
            except Exception as e:
                last_error = e
                error_type = type(e).__name__

                # 判断是否应该重试
                should_retry = (
                    max_retries > 0 and
                    attempt < max_retries and
                    (error_type in ['TimeoutError', 'timeout', 'APITimeoutError',
                                   'ConnectionError', 'ConnectionTimeout',
                                   'ReadTimeout', 'ConnectTimeout'])
                )

                if should_retry:
                    logger.warning(f"[SPAWN_SUBAGENT] Attempt {attempt + 1}/{max_retries + 1} failed: {error_type}: {e}")
                    logger.warning(f"[SPAWN_SUBAGENT] Retrying...")
                    import time
                    time.sleep(2 ** attempt)  # 指数退避
                else:
                    break

        # 所有重试都失败，返回错误信息
        import traceback
        elapsed_time = time.time() - start_time
        error_msg = f"Error: spawn_subagent failed after {attempt + 1} attempt(s): {type(last_error).__name__}: {last_error}"

        # 记录失败执行的统计信息
        logger.error(f"[spawn_subagent] FAILED - call_id={call_id}, elapsed={elapsed_time:.2f}s, attempts={attempt + 1}, error={type(last_error).__name__}")

        # 提供更友好的错误提示
        error_type = type(last_error).__name__
        if 'Timeout' in error_type or 'timeout' in str(last_error):
            error_msg += f"\n\n提示: 任务执行超时（{actual_timeout}秒）。建议："
            error_msg += "\n1. 增加 timeout_seconds 参数（如 900 秒）"
            error_msg += "\n2. 使用更快的模型（如 doubao-seed-2-0-lite）"
            error_msg += "\n3. 简化任务描述"
        elif 'Connection' in error_type or 'Network' in error_type:
            error_msg += "\n\n提示: 网络连接失败。建议："
            error_msg += "\n1. 检查网络连接"
            error_msg += "\n2. 增加 max_retries 参数（如 2）"

        logger.error(f"[SPAWN_SUBAGENT] Exception: {error_msg}", exc_info=True)
        return error_msg

    @tool(description="读取子Agent的完整执行日志", category="agent")
    def read_subagent_log(self, log_path: str) -> str:
        """
        读取子代理的完整执行日志

        当 spawn_subagent 使用 summarize_output=True 时，完整输出会保存到 VFS。
        此方法用于读取那些完整日志。

        Args:
            log_path: VFS 日志文件路径，如 "workspace/subagent_logs/2024-01-15_10-30-00_xxx.md"

        Returns:
            完整的日志内容，包含原始任务和完整输出
        """
        # 验证路径格式
        if not log_path.startswith("workspace/subagent_logs/"):
            return "Error: 无效的日志路径，应为 workspace/subagent_logs/... 格式"

        # 检查文件扩展名
        if not log_path.endswith(".md"):
            return "Error: 日志文件应为 .md 格式"

        try:
            # 使用 file_read 读取内容
            content = self.file_read(log_path)
            return content
        except Exception as e:
            return f"Error: 读取日志失败: {e}"

    @tool(description="创建文件分享链接", category="file")
    def create_share_link(
        self,
        path: str,
        mode: str = "share",
        password: Optional[str] = None
    ) -> str:
        """
        创建分享链接

        Args:
            path: VFS文件路径，如 "workspace/output/test.2dggb"
            mode: "share" 生成 hash 链接 或 "path" 路径映射
            password: 可选密码保护

        Returns:
            分享链接 URL
        """
        from services.share_service import create_share_link as _create_share_link

        # 确保路径格式正确
        vfs_path = path
        if not vfs_path.startswith("/"):
            vfs_path = f"/{vfs_path}"

        result = _create_share_link(
            vfs_path=vfs_path,
            mode=mode,
            password=password,
            user_id=self.user_id,
            expires_hours=24 * 7,  # 默认7天过期
            agent_hash=self.agent_hash,
        )

        if result is None:
            return "Error: 创建分享链接失败（可能是敏感文件或无效路径）"

        return result["url"]

    @tool(description="生成一次性登录码（用于登录静态网站文件管理器）。当用户想要访问工作区文件管理界面时调用此工具。", category="agent")
    def generate_totp(self, description: str = "登录文件管理器") -> str:
        """
        生成一次性登录码（用于登录静态网站文件管理器）

        当用户想要访问工作区文件管理界面时，生成一个 6 位登录码。
        用户在 https://{hash}.feclaw.chat/files/?totp=123456 访问即可登录。

        Args:
            description: 登录用途描述，默认为"登录文件管理器"

        Returns:
            包含登录码和完整链接的提示信息
        """
        from services.totp_service import totp_service
        from models.database import SessionLocal
        from models.agent_profile import AgentProfile

        db = SessionLocal()
        try:
            # 查找用户的 Agent
            agent = db.query(AgentProfile).filter(
                AgentProfile.user_id == int(self.user_id)
            ).first()

            if not agent:
                # 如果没有 Agent，创建一个
                agent = totp_service.create_agent(int(self.user_id))

            # 生成当前 TOTP 码
            code = totp_service.generate_code(agent.totp_secret)

            # 计算过期时间
            from datetime import datetime, timedelta
            expire = datetime.now() + timedelta(minutes=5)

            return f"""Code: {code}
过期时间: {expire.strftime("%Y-%m-%d %H:%M:%S")}
面板链接: https://{agent.hash}.{settings.FECLAW_CDN_DOMAIN}/login?totp={code}

以上输出具有强时效性，务必在下次重新调用此工具，以获得最新结果"""
        finally:
            db.close()

    def return_tool(self, path: str, message: str) -> str:
        """
        Sub-agent 返回结果（用于 Agent 间通信）

        Args:
            path: 返回结果的文件路径
            message: 返回的消息内容

        Returns:
            确认信息
        """
        # 将结果写入文件
        result = self.file_write(path, message)
        return f"OK: 结果已返回到 {path}"

    def _get_config(self, key: str, default: str = "") -> str:
        """获取配置项（按 agent_hash+key 过滤）"""
        from models.database import AgentConfig, SessionLocal
        db = SessionLocal()
        try:
            q = db.query(AgentConfig).filter(AgentConfig.key == key)
            if self.agent_hash:
                q = q.filter(AgentConfig.agent_hash == self.agent_hash)
            config = q.first()
            return config.value if config else default
        finally:
            db.close()

    @tool(description="自动分析用户输入并在需要时建议加载相关会话（内部使用）", category="agent")
    def auto_suggest_session(self, user_input: str) -> str:
        """
        自动分析用户意图并建议加载相关会话

        Args:
            user_input: 用户当前输入

        Returns:
            如果应该加载会话，返回 JSON:
            {"action": "load", "session_id": "xxx", "auto": true/false}

            如果不需要加载会话，返回空字符串 ""
        """
        import json

        # 分析意图
        intent_result = self.analyze_intent(user_input)

        try:
            intent_data = json.loads(intent_result)
        except:
            return ""  # 分析失败，不干预

        intent = intent_data.get("intent", "")
        confidence = intent_data.get("confidence", 0)
        related_session_id = intent_data.get("related_session_id")

        # 只有 continue_topic 且置信度 > 0.7 才考虑自动加载
        if intent != "continue_topic" or confidence < 0.7 or not related_session_id:
            return ""

        # 检查 auto_load 配置
        auto_load = self._get_config("session.auto_load", "true").lower() == "true"

        return json.dumps({
            "action": "load",
            "session_id": related_session_id,
            "auto": auto_load,
            "reason": intent_data.get("reason", "")
        })

    def analyze_intent(self, user_input: str) -> str:
        """
        分析用户意图：是否想继续某个之前的会话

        Args:
            user_input: 用户当前输入

        Returns:
            JSON格式的意图分析结果，包含:
            - intent: "continue_topic" | "new_topic" | "unclear"
            - confidence: 0-1 的置信度
            - related_session_id: 可能相关的会话ID（如果有）
            - reason: 分析理由
        """
        import json
        from concurrent.futures import ThreadPoolExecutor
        from models.database import ConversationSession, SessionLocal
        from services.llm_service import LLMService

        if not user_input or len(user_input.strip()) < 3:
            return json.dumps({"intent": "unclear", "confidence": 0, "related_session_id": None, "reason": "输入太短"})

        user_input = user_input.strip()
        db = SessionLocal()
        try:
            # Get recent sessions for context
            recent_sessions = db.query(ConversationSession).filter(
                ConversationSession.user_id == self.user_id,
                ConversationSession.is_archived == False
            ).order_by(ConversationSession.updated_at.desc()).limit(5).all()

            if not recent_sessions:
                return json.dumps({"intent": "new_topic", "confidence": 1.0, "related_session_id": None, "reason": "没有历史会话"})

            # Build context for LLM analysis
            session_contexts = []
            for s in recent_sessions:
                topic = s.topic or '未分类'
                summary = s.summary or '无摘要'
                session_contexts.append(f"- session_id: {s.session_id}, topic: {topic}, summary: {summary}")

            context_text = "\n".join(session_contexts)

            prompt = f"""你是一个意图分析助手。用户当前输入："{user_input}"

参考的历史会话：
{context_text}

请分析用户是否想继续某个之前的会话，还是想开启一个新话题。

分析标准：
- 如果用户明确提到之前讨论的内容、引用之前的话题关键词、使用"继续"、"之前"、"那个"等词汇 → continue_topic
- 如果用户提到具体的session_id → continue_topic
- 如果用户明显在问新问题、与之前话题无关 → new_topic
- 意图不明确 → unclear

请返回JSON格式（不带markdown代码块）：
{{"intent": "continue_topic|new_topic|unclear", "confidence": 0.0-1.0, "related_session_id": "如果intent是continue_topic，填入最相关的session_id，否则填null", "reason": "分析理由（简短中文）"}}
"""

            llm = LLMService()

            def _run_async_in_thread():
                async def collect():
                    result = ""
                    async for chunk in llm.chat([{"role": "user", "content": prompt}], provider="deepseek"):
                        result += chunk
                    return result.strip()

                return asyncio.run(collect())

            try:
                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(_run_async_in_thread)
                    return future.result(timeout=30)
            except Exception as e:
                return json.dumps({"intent": "error", "confidence": 0, "related_session_id": None, "reason": str(e)})
        finally:
            db.close()

    # ========== 平台公共文档加载 ==========

    def load_public_docs(self, doc_name: str = "index.md") -> str:
        """
        从 /public/feclaw/ 加载公共文档（平台信息，不含人格设定）

        平台信息由管理员维护，包含网关功能说明等。
        不含任何人格设定、性格、Emoji。

        Args:
            doc_name: 文档名称，默认 "index.md"

        Returns:
            文档内容，如果不存在返回空字符串
        """
        try:
            path = f"/public/feclaw/{doc_name}"
            content = self._vfs.cat(path)
            if content and not content.startswith("[Error") and not content.startswith("Error"):
                logger.info(f"[AgentTools] Loaded public doc: {path} ({len(content)} chars)")
                return content
        except Exception as e:
            logger.warning(f"[AgentTools] load_public_docs failed: {e}")
        return ""

    def build_system_prompt(self, soul_content: str = "", identity_content: str = "",
                             user_content: str = "", memory_content: str = "",
                             include_platform_info: bool = True) -> str:
        """
        构建完整的 system prompt。

        层次结构：
        1. 平台信息层（来自 /public/feclaw/index.md）- 仅含网关功能说明
        2. 人格设定层（来自 SOUL.md）- 用户配置的人格
        3. 身份配置层（来自 IDENTITY.md）
        4. 用户信息层（来自 USER.md）
        5. 长期记忆层（来自 memory/）

        重要原则：
        - 平台不植入任何人格设定、性格、Emoji
        - 平台只插入平台相关信息（如网关功能说明）
        - 人格设定完全来自用户配置（SOUL.md/IDENTITY.md）

        Args:
            soul_content: SOUL.md 内容（用户配置的人格）
            identity_content: IDENTITY.md 内容
            user_content: USER.md 内容
            memory_content: memory/ 目录内容摘要
            include_platform_info: 是否加载平台信息（默认 True）

        Returns:
            完整的 system prompt 字符串
        """
        parts = []

        # 1. 平台信息层（来自 /public/feclaw/）
        if include_platform_info:
            platform_info = self.load_public_docs("index.md")
            if platform_info:
                parts.append(f"【平台信息】\n{platform_info}")
            # tools.md 按需读取，不自动注入系统提示词

        # 2. 人格设定层（来自 SOUL.md）
        if soul_content:
            parts.append(f"【人格设定】\n{soul_content}")

        # 3. 身份配置层（来自 IDENTITY.md）
        if identity_content:
            parts.append(f"【身份配置】\n{identity_content}")

        # 4. 用户信息层（来自 USER.md）
        if user_content:
            parts.append(f"【用户信息】\n{user_content}")

        # 5. 长期记忆层
        if memory_content:
            parts.append(f"【长期记忆】\n{memory_content}")

        # 默认提示（工具调用原则）
        from datetime import datetime
        current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        default_hint = f"""【重要：工具调用原则】
- 当需要获取信息或执行操作时，必须真正调用工具，不要编造或复用历史结果。
- 历史消息中带有 [⚠️ 历史工具调用结果/历史错误信息] 标记的内容可能已过时，请重新调用工具确认当前状态。
- 即使历史中某个工具曾报错，也请再次尝试调用，因为问题可能已修复。

【当前时间】
{current_time}

在调用涉及时效性的工具（如 generate_totp）前，请先检查历史结果是否已过期。如果历史结果的时间戳早于当前时间，请重新调用工具。"""

        if parts:
            return "\n\n".join(parts) + "\n\n" + default_hint
        else:
            return default_hint

    # ========== 工具结果截断（P0-Tool-Result-Budget） ==========

    # 工具结果截断阈值配置
    TOOL_RESULT_MAX_SIZE = 50000      # 50KB - 超过此大小保存到 VFS
    TOOL_RESULT_PREVIEW_SIZE = 2000   # 2KB - 保留在上下文中的预览大小

    def _truncate_tool_result(
        self,
        result: str,
        tool_name: str = "",
        tool_args: Dict = None,
        call_id: str = None
    ) -> str:
        """
        截断超大的工具结果（P0-Tool-Result-Budget 功能）

        当工具结果超过 50KB 时，将完整结果保存到 VFS，
        仅返回 2KB 预览 + 提示信息，避免上下文膨胀。

        Args:
            result: 工具返回的原始结果字符串
            tool_name: 工具名称（用于日志和路径生成）
            tool_args: 工具参数（用于日志）
            call_id: 调用 ID（用于路径生成，可选）

        Returns:
            截断后的结果字符串（如果需要截断）或原始结果
        """
        import uuid

        # 处理 None 或非字符串结果
        if result is None:
            return ""
        if not isinstance(result, str):
            result = str(result)

        # 计算字节大小（UTF-8）
        result_bytes = len(result.encode('utf-8'))

        # 未超过阈值，直接返回
        if result_bytes <= self.TOOL_RESULT_MAX_SIZE:
            return result

        # 超过阈值，需要截断
        logger.info(f"[P0-Tool-Result-Budget] 工具 {tool_name} 结果 {result_bytes} bytes > {self.TOOL_RESULT_MAX_SIZE}，开始截断")

        # 生成保存路径：workspace/tool_results/YYYY-MM-DD_HH-MM-SS_call_id.md
        now = datetime.now()
        date_str = now.strftime("%Y-%m-%d")
        time_str = now.strftime("%H-%M-%S")
        if call_id:
            # 使用提供的 call_id，截取前 8 位
            safe_id = call_id[:8] if len(call_id) >= 8 else call_id
        else:
            # 自动生成 ID
            safe_id = uuid.uuid4().hex[:8]
        filename = f"{date_str}_{time_str}_{safe_id}.md"
        vfs_path = f"workspace/tool_results/{filename}"

        # 构建完整内容（包含元信息）
        full_content = f"""# 工具结果详情

**工具**: {tool_name}
**时间**: {now.strftime("%Y-%m-%d %H:%M:%S")}
**大小**: {result_bytes} bytes

## 参数
```json
{json.dumps(tool_args or {}, ensure_ascii=False, indent=2)}
```

## 结果
{result}
"""

        # 保存到 VFS
        write_result = self.file_write(path=vfs_path, content=full_content)

        # 构建截断后的预览
        preview_bytes = result[:self.TOOL_RESULT_PREVIEW_SIZE]
        # 尝试在预览边界处保持完整性（避免截断中文字符）
        while len(preview_bytes.encode('utf-8')) > self.TOOL_RESULT_PREVIEW_SIZE:
            preview_bytes = preview_bytes[:-1]

        # 构建提示信息
        if "OK" in write_result or "已写入" in write_result:
            hint = f"\n\n---\n[结果超过 50KB ({result_bytes} bytes)，已保存到 VFS: `{vfs_path}`，此处仅显示前 2KB 预览]\n---\n\n"
            return preview_bytes + hint
        else:
            # 写入失败，仍返回截断结果但提示保存失败
            hint = f"\n\n---\n[结果超过 50KB，尝试保存到 VFS 失败: {write_result}，此处仅显示前 2KB 预览]\n---\n\n"
            return preview_bytes + hint

