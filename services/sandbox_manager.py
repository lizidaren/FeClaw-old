"""
SandboxManager - 沙箱 Python 执行管理器
在真实 subprocess 中执行 Python 代码，使用 ulimit 进行资源限制
"""

import os
import re
import uuid
import subprocess
import resource
import logging
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class SandboxConfig:
    """沙箱配置"""
    memory_limit_mb: int = 128
    execution_timeout: int = 300  # 5分钟超时（之前30秒太短）
    max_processes: int = 10
    max_open_files: int = 64


@dataclass
class ExecResult:
    """执行结果"""
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool = False


@dataclass
class BackgroundTask:
    """后台任务"""
    id: str
    name: str
    process: subprocess.Popen
    port: Optional[int] = None
    output_buffer: deque = field(default_factory=lambda: deque(maxlen=1000))
    status: str = "running"  # running, stopped, completed
    created_at: float = field(default_factory=lambda: __import__("time").time())


class SandboxManager:
    """管理沙箱 Python 执行"""

    def __init__(self, vfs, user_id: str):
        self.vfs = vfs
        self.user_id = str(user_id)
        self.config = SandboxConfig()
        self._sandbox_dir = f"/tmp/sandbox/{user_id}"
        self._background_tasks: Dict[str, BackgroundTask] = {}
        self._local_dir_initialized = False

    def _ensure_local_dir(self) -> str:
        """确保本地沙箱目录存在"""
        sandbox_root = f"/tmp/sandbox/{self.user_id}"
        vfs_dir = os.path.join(sandbox_root, "vfs")
        os.makedirs(vfs_dir, exist_ok=True)
        return sandbox_root

    def _sync_vfs_to_local(self) -> str:
        """
        同步 VFS 文件从 COS 到本地目录
        返回本地 VFS 根目录路径
        """
        sandbox_root = self._ensure_local_dir()
        vfs_local_root = os.path.join(sandbox_root, "vfs")

        try:
            # 获取用户工作空间的所有对象
            base_path = self.vfs.base_path
            objects = self.vfs.storage.list_objects(base_path)

            for obj in objects:
                key = obj["Key"]
                # 计算相对路径
                rel_path = key[len(base_path):].lstrip("/")

                if not rel_path:
                    continue

                # 构建本地文件路径
                local_path = os.path.join(vfs_local_root, rel_path)

                # 确保父目录存在
                parent_dir = os.path.dirname(local_path)
                if parent_dir:
                    os.makedirs(parent_dir, exist_ok=True)

                if rel_path.endswith("/"):
                    # 目录：创建目录标记
                    os.makedirs(local_path, exist_ok=True)
                else:
                    # 文件：下载内容
                    try:
                        content = self.vfs.storage.get_file_content(key)
                        if content is not None:
                            with open(local_path, "wb") as f:
                                f.write(content)
                    except Exception as e:
                        logger.warning(f"[Sandbox] Failed to download {key}: {e}")

            logger.info(f"[Sandbox] Synced VFS to {vfs_local_root}")
            return vfs_local_root

        except Exception as e:
            logger.error(f"[Sandbox] VFS sync failed: {e}")
            return vfs_local_root

    def _sync_local_to_vfs(self):
        """同步本地修改回 VFS"""
        sandbox_root = f"/tmp/sandbox/{self.user_id}"
        vfs_local_root = os.path.join(sandbox_root, "vfs")

        if not os.path.exists(vfs_local_root):
            return

        base_path = self.vfs.base_path

        try:
            for root, dirs, files in os.walk(vfs_local_root):
                for filename in files:
                    local_path = os.path.join(root, filename)
                    rel_path = os.path.relpath(local_path, vfs_local_root)

                    # 跳过 .directory 等特殊文件
                    if filename.startswith("."):
                        continue

                    # 构建 COS key
                    cos_key = f"{base_path}{rel_path}"

                    # 读取本地内容并上传
                    try:
                        with open(local_path, "rb") as f:
                            content = f.read()
                        self.vfs.storage.put_object(cos_key, content)
                    except Exception as e:
                        logger.warning(f"[Sandbox] Failed to upload {cos_key}: {e}")

            logger.info(f"[Sandbox] Synced local changes back to VFS")

        except Exception as e:
            logger.error(f"[Sandbox] Local-to-VFS sync failed: {e}")

    def exec_code(self, code: str, timeout: int = None, cwd: str = None) -> ExecResult:
        """
        执行 Python 代码字符串

        Args:
            code: Python 代码
            timeout: 超时秒数

        Returns:
            ExecResult 对象
        """
        if timeout is None:
            timeout = self.config.execution_timeout

        # 同步 VFS 到本地
        vfs_local_root = self._sync_vfs_to_local()

        # 确定工作目录
        if cwd:
            # 将 VFS 路径映射到本地路径
            effective_cwd = os.path.join(vfs_local_root, cwd.lstrip("/"))
        else:
            effective_cwd = vfs_local_root

        # 创建临时脚本文件
        script_path = os.path.join(self._sandbox_dir, f"exec_{uuid.uuid4().hex[:8]}.py")

        try:
            # 确保目录存在
            os.makedirs(os.path.dirname(script_path), exist_ok=True)

            # 写入代码
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(code)

            return self._run_subprocess(script_path, timeout, effective_cwd)

        except Exception as e:
            return ExecResult(
                stdout="",
                stderr=f"Error preparing script: {e}",
                exit_code=1
            )
        finally:
            # 清理临时脚本
            try:
                if os.path.exists(script_path):
                    os.unlink(script_path)
            except:
                pass

    def _run_subprocess(self, script_path: str, timeout: int, cwd: str = None) -> ExecResult:
        """运行子进程执行 Python 脚本"""

        env = os.environ.copy()
        # 设置 PYTHONPATH 包含 VFS 目录
        if cwd:
            pythonpath = cwd
            if "PYTHONPATH" in env:
                pythonpath = f"{cwd}:{env['PYTHONPATH']}"
            env["PYTHONPATH"] = pythonpath

        # 构建命令
        cmd = ["python3", script_path]

        # 如果没有指定 cwd，使用 VFS 目录
        if cwd is None:
            cwd = self._sandbox_dir

        try:
            # 使用 subprocess.run 执行，设置资源限制
            process = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd,
                env=env,
                preexec_fn=SandboxManager._make_preexec_fn(self.config)
            )

            return ExecResult(
                stdout=process.stdout,
                stderr=process.stderr,
                exit_code=process.returncode
            )

        except subprocess.TimeoutExpired:
            return ExecResult(
                stdout="",
                stderr=f"Execution timed out after {timeout} seconds",
                exit_code=124,
                timed_out=True
            )
        except Exception as e:
            return ExecResult(
                stdout="",
                stderr=f"Execution error: {e}",
                exit_code=1
            )

    @staticmethod
    def _make_preexec_fn(config: SandboxConfig):
        """创建 preexec_fn 闭包（在子进程中设置资源限制）"""
        def preexec():
            # 内存限制 (bytes)
            memory_bytes = config.memory_limit_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
            # CPU 时间限制（秒）
            resource.setrlimit(resource.RLIMIT_CPU, (config.execution_timeout, config.execution_timeout))
            # 最大进程数
            resource.setrlimit(resource.RLIMIT_NPROC, (config.max_processes, config.max_processes))
            # 最大打开文件数
            resource.setrlimit(resource.RLIMIT_NOFILE, (config.max_open_files, config.max_open_files))
        return preexec

    def exec_command(self, command: str, timeout: int = None, cwd: str = None) -> ExecResult:
        """
        执行 Python 命令字符串

        支持格式：
        - python3 -c "code"
        - python3 script.py
        - python -c "code"
        - python script.py

        Args:
            command: 命令字符串
            timeout: 超时秒数
            cwd: 工作目录（VFS 路径，如 /workspace）

        Returns:
            ExecResult 对象
        """
        if timeout is None:
            timeout = self.config.execution_timeout

        command = command.strip()

        # 解析命令
        if command.startswith("python3 -c ") or command.startswith("python -c "):
            # 单行代码执行
            match = re.match(r'(python3?)\s+-c\s+["\'](.+)["\']\s*$', command)
            if not match:
                # 尝试更灵活的匹配
                parts = command.split(" -c ", 1)
                if len(parts) == 2:
                    code = parts[1].strip().strip("\"'")
                else:
                    return ExecResult(
                        stdout="",
                        stderr=f"Error: Invalid command format: {command}",
                        exit_code=1
                    )
            else:
                code = match.group(2)

            return self.exec_code(code, timeout, cwd=cwd)

        elif command.startswith("python3 ") or command.startswith("python "):
            # 脚本执行
            parts = command.split(None, 1)
            if len(parts) < 2:
                return ExecResult(
                    stdout="",
                    stderr="Error: No script specified",
                    exit_code=1
                )

            script_arg = parts[1].strip()

            # 如果是 -m module 格式，需要特殊处理（简化版本：运行 python3 -m module）
            if script_arg.startswith("-m "):
                module_name = script_arg[3:].strip()
                code = f"import {module_name}"
                return self.exec_code(code, timeout, cwd=cwd)

            # 提取脚本路径
            script_path = script_arg.split()[0]

            # 同步 VFS 并获取脚本内容
            vfs_local_root = self._sync_vfs_to_local()

            # 确定工作目录
            if cwd:
                effective_cwd = os.path.join(vfs_local_root, cwd.lstrip("/"))
            else:
                effective_cwd = vfs_local_root

            # 尝试从 VFS 本地目录找脚本
            local_script = os.path.join(vfs_local_root, script_path.lstrip("/"))

            if not os.path.exists(local_script):
                # 如果有 cwd，尝试在 cwd 目录下找
                if cwd:
                    local_script = os.path.join(effective_cwd, script_path)

            if not os.path.exists(local_script):
                # 尝试在 sandbox 目录查找
                local_script = os.path.join(self._sandbox_dir, script_path.lstrip("/"))

            if not os.path.exists(local_script):
                return ExecResult(
                    stdout="",
                    stderr=f"Error: Script not found: {script_path}",
                    exit_code=1
                )

            return self._run_subprocess(local_script, timeout, effective_cwd)

        elif command == "python3" or command == "python":
            # 交互模式（简化）
            return ExecResult(
                stdout="",
                stderr="Interactive Python not supported. Use python3 -c 'code' or python3 script.py",
                exit_code=1
            )

        else:
            return ExecResult(
                stdout="",
                stderr=f"Error: Unknown Python command format",
                exit_code=1
            )

    def start_background(self, code: str, name: str = None, port: int = None) -> str:
        """
        启动后台 Python 任务

        Args:
            code: Python 代码
            name: 任务名称（可选）
            port: 监听端口（可选）

        Returns:
            task_id
        """
        # 生成任务 ID
        task_id = uuid.uuid4().hex[:12]
        if not name:
            name = f"python_task_{task_id}"

        # 同步 VFS
        vfs_local_root = self._sync_vfs_to_local()

        # 创建脚本文件
        script_path = os.path.join(self._sandbox_dir, f"bg_{task_id}.py")

        try:
            os.makedirs(os.path.dirname(script_path), exist_ok=True)
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(code)

            env = os.environ.copy()
            pythonpath = vfs_local_root
            if "PYTHONPATH" in env:
                pythonpath = f"{vfs_local_root}:{env['PYTHONPATH']}"
            env["PYTHONPATH"] = pythonpath

            # 启动子进程
            process = subprocess.Popen(
                ["python3", script_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=vfs_local_root,
                env=env,
                preexec_fn=SandboxManager._make_preexec_fn(self.config)
            )

            # 创建后台任务
            task = BackgroundTask(
                id=task_id,
                name=name,
                process=process,
                port=port
            )

            # 启动输出读取线程
            def _read_output(stream, buffer, prefix=""):
                """从流中读取输出到缓冲区"""
                try:
                    for line in stream:
                        buffer.append(f"{prefix}{line.rstrip()}")
                except Exception:
                    logger.debug(f"Error reading output stream with prefix '{prefix}'")

            stdout_thread = threading.Thread(
                target=_read_output, args=(process.stdout, task.output_buffer), daemon=True
            )
            stderr_thread = threading.Thread(
                target=_read_output, args=(process.stderr, task.output_buffer, "[stderr] "), daemon=True
            )
            stdout_thread.start()
            stderr_thread.start()

            self._background_tasks[task_id] = task

            logger.info(f"[Sandbox] Started background task {task_id}: {name}")
            return task_id

        except Exception as e:
            logger.error(f"[Sandbox] Failed to start background task: {e}")
            return f"Error: {e}"

    def stop_background(self, task_id: str) -> bool:
        """停止后台任务"""
        task = self._background_tasks.get(task_id)
        if not task:
            return False

        try:
            task.process.terminate()
            # 等待最多 5 秒
            try:
                task.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                task.process.kill()
                task.process.wait()

            # 清理
            del self._background_tasks[task_id]
            logger.info(f"[Sandbox] Stopped background task {task_id}")
            return True

        except Exception as e:
            logger.error(f"[Sandbox] Failed to stop task {task_id}: {e}")
            return False

    def list_background_tasks(self) -> List[dict]:
        """列出所有后台任务"""
        result = []
        for task_id, task in self._background_tasks.items():
            # 检查进程状态
            poll_result = task.process.poll()
            is_running = poll_result is None
            exit_code = poll_result if not is_running else None

            result.append({
                "task_id": task_id,
                "name": task.name,
                "running": is_running,
                "exit_code": exit_code,
                "port": task.port
            })

        return result

    def get_task_output(self, task_id: str, lines: int = 50) -> str:
        """获取后台任务输出"""
        task = self._background_tasks.get(task_id)
        if not task:
            return f"Error: Task {task_id} not found"

        output_lines = []

        # 从输出缓冲区获取
        buffer_lines = list(task.output_buffer)
        output_lines.extend(buffer_lines[-lines:])

        return "\n".join(output_lines)
