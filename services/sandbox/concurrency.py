"""并发控制 + 数据结构

- SandboxConfig, ExecResult, BackgroundTask: 数据类
- SandboxConcurrencyLimiter: 全局并发限制器
- _global_concurrency_limiter: 默认实例
- Token 管理: register/unregister/validate sandbox token (SQLite 跨进程共享)
"""
import logging
import secrets
import sqlite3
import threading
import subprocess
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, Optional

from config import settings

logger = logging.getLogger(__name__)


# ============================================================================
# Data Classes
# ============================================================================


@dataclass
class SandboxConfig:
    """沙箱配置"""
    memory_limit_mb: int = 128
    execution_timeout: int = 300
    max_processes: int = 10
    max_open_files: int = 64
    max_file_size: int = 100 * 1024 * 1024  # 100 MB


@dataclass
class ExecResult:
    """执行结果"""
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool = False
    sandbox_id: str = ""


@dataclass
class BackgroundTask:
    """后台任务"""
    id: str
    name: str
    process: subprocess.Popen
    port: Optional[int] = None
    output_buffer: deque = field(default_factory=lambda: deque(maxlen=1000))
    status: str = "running"
    created_at: float = field(default_factory=time.time)
    sandbox_token: str = ""


# ============================================================================
# Global Concurrent Limiter
# ============================================================================


class SandboxConcurrencyLimiter:
    """全局沙箱并发限制器（最多 N 个并发）"""

    def __init__(self, max_concurrent: int = 5):
        self._max = max_concurrent
        self._running: Dict[str, float] = {}  # sandbox_id → started_at
        self._queue: deque = deque()  # (sandbox_id, event)
        self._lock = threading.RLock()

    def acquire(self, sandbox_id: str) -> bool:
        """尝试获取执行槽位，如果满了返回 False"""
        with self._lock:
            if len(self._running) < self._max:
                self._running[sandbox_id] = time.time()
                return True
            return False

    def release(self, sandbox_id: str):
        """释放执行槽位"""
        with self._lock:
            self._running.pop(sandbox_id, None)

    @property
    def running_count(self) -> int:
        with self._lock:
            return len(self._running)

    @property
    def max_concurrent(self) -> int:
        return self._max

    @property
    def queue_length(self) -> int:
        with self._lock:
            return len(self._queue)

    @property
    def total_running(self) -> int:
        with self._lock:
            return len(self._running)


# 全局并发限制器
_global_concurrency_limiter = SandboxConcurrencyLimiter(
    max_concurrent=settings.SANDBOX_MAX_CONCURRENT
)


# ============================================================================
# Sandbox Token Management (UDS auth, SQLite-backed for cross-process sharing)
# ============================================================================

_TOKEN_DB_PATH = "/tmp/feclaw_sandbox_tokens.db"


def _ensure_token_db():
    """确保 token 数据库表存在"""
    conn = sqlite3.connect(_TOKEN_DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS sandbox_tokens (token TEXT PRIMARY KEY, agent_hash TEXT)")
    conn.commit()
    conn.close()


def register_sandbox_token(agent_hash: str) -> str:
    """注册 sandbox token（SQLite 存储，跨进程共享）"""
    token = secrets.token_hex(16)
    key = agent_hash if agent_hash else "default"
    conn = sqlite3.connect(_TOKEN_DB_PATH)
    conn.execute("INSERT OR REPLACE INTO sandbox_tokens (token, agent_hash) VALUES (?, ?)", (token, key))
    conn.commit()
    conn.close()
    return token


def unregister_sandbox_token(token: str):
    """注销 sandbox token"""
    if not token:
        return
    conn = sqlite3.connect(_TOKEN_DB_PATH)
    conn.execute("DELETE FROM sandbox_tokens WHERE token = ?", (token,))
    conn.commit()
    conn.close()


def validate_sandbox_token(agent_hash: str, token: str) -> bool:
    """验证 token 是否匹配 agent_hash"""
    if not agent_hash or not token:
        return False
    conn = sqlite3.connect(_TOKEN_DB_PATH)
    cursor = conn.execute("SELECT agent_hash FROM sandbox_tokens WHERE token = ?", (token,))
    row = cursor.fetchone()
    conn.close()
    return row is not None and row[0] == agent_hash


def _cleanup_expired_tokens():
    """清理所有过期 token（sandbox 完成后如有残留）"""
    conn = sqlite3.connect(_TOKEN_DB_PATH)
    conn.execute("DELETE FROM sandbox_tokens")
    conn.commit()
    conn.close()


# 确保 token 数据库在模块加载时已初始化
_ensure_token_db()
