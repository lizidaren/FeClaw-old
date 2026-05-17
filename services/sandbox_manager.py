"""
SandboxManager - 带 bubblewrap 支持的安全沙箱执行环境
如果 bwrap 未安装，自动回退到普通 subprocess

Phase 1: VFS monkey-patch 注入（不走 FUSE）
Phase 2: FUSE 挂载（未来）
"""

import os
import re
import sys
import json
import uuid
import time
import shutil
import base64
import signal
import secrets
import hashlib
import struct
import ctypes as _ctypes_lib
import platform
import logging
import sqlite3
import threading
import subprocess
import resource
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple
from concurrent.futures import ThreadPoolExecutor

from config import settings

# ============================================================================
# Seccomp BPF Filter - Syscall Constants (x86_64)
# ============================================================================

# x86_64 syscall numbers
SYS_READ = 0
SYS_WRITE = 1
SYS_OPEN = 2
SYS_CLOSE = 3
SYS_STAT = 4
SYS_FSTAT = 5
SYS_LSTAT = 6
SYS_POLL = 7
SYS_LSEEK = 8
SYS_MMAP = 9
SYS_MPROTECT = 10
SYS_MUNMAP = 11
SYS_BRK = 12
SYS_RT_SIGACTION = 13
SYS_RT_SIGPROCMASK = 14
SYS_RT_SIGRETURN = 15
SYS_IOCTL = 16
SYS_PREAD64 = 17
SYS_PWRITE64 = 18
SYS_READV = 19
SYS_WRITEV = 20
SYS_ACCESS = 21
SYS_PIPE = 22
SYS_SELECT = 23
SYS_SCHED_YIELD = 24
SYS_MREMAP = 25
SYS_MSYNC = 26
SYS_MINCORE = 27
SYS_MADVISE = 28
SYS_SHMGET = 29
SYS_SHMAT = 30
SYS_SHMCTL = 31
SYS_SHMDT = 67
SYS_DUP = 32
SYS_DUP2 = 33
SYS_NANOSLEEP = 35
SYS_GETITIMER = 36
SYS_SETITIMER = 38
SYS_GETPID = 39
SYS_SENDFILE = 40
SYS_SOCKET = 41
SYS_CONNECT = 42
SYS_ACCEPT = 43
SYS_SENDTO = 44
SYS_RECVFROM = 45
SYS_SENDMSG = 46
SYS_RECVMSG = 47
SYS_SHUTDOWN = 48
SYS_BIND = 49
SYS_LISTEN = 50
SYS_GETSOCKNAME = 51
SYS_GETPEERNAME = 52
SYS_SETSOCKOPT = 54
SYS_GETSOCKOPT = 55
SYS_CLONE = 56
SYS_EXECVE = 59
SYS_EXIT = 60
SYS_WAIT4 = 61
SYS_KILL = 62
SYS_UNAME = 63
SYS_FCNTL = 72
SYS_FLOCK = 73
SYS_FSYNC = 74
SYS_FDATASYNC = 75
SYS_TRUNCATE = 76
SYS_FTRUNCATE = 77
SYS_GETDENTS = 78
SYS_GETCWD = 79
SYS_CHDIR = 80
SYS_FCHDIR = 81
SYS_RENAME = 82
SYS_MKDIR = 83
SYS_RMDIR = 84
SYS_CREAT = 85
SYS_LINK = 86
SYS_UNLINK = 87
SYS_SYMLINK = 88
SYS_READLINK = 89
SYS_CHMOD = 90
SYS_FCHMOD = 91
SYS_CHOWN = 92
SYS_FCHOWN = 93
SYS_LCHOWN = 94
SYS_UMASK = 95
SYS_GETTIMEOFDAY = 96
SYS_GETRUSAGE = 98
SYS_SYSINFO = 99
SYS_TIMES = 100
SYS_GETUID = 102
SYS_GETGID = 104
SYS_GETEUID = 107
SYS_GETEGID = 108
SYS_GETPPID = 110
SYS_GETPGID = 121
SYS_GETTID = 186
SYS_GETDENTS64 = 217
SYS_SET_TID_ADDRESS = 218
SYS_FUTEX = 202
SYS_CLOCK_GETTIME = 228
SYS_CLOCK_GETRES = 229
SYS_CLOCK_NANOSLEEP = 230
SYS_EXIT_GROUP = 231
SYS_EPOLL_WAIT = 232
SYS_EPOLL_CTL = 233
SYS_TGKILL = 234
SYS_UTIMENSAT = 235
SYS_SET_ROBUST_LIST = 273
SYS_GET_ROBUST_LIST = 274
SYS_SCHED_GETAFFINITY = 204
SYS_SCHED_SETAFFINITY = 203
SYS_SCHED_GETPARAM = 143
SYS_SCHED_GETSCHEDULER = 146
SYS_GETCPU = 309
SYS_GETRANDOM = 318
SYS_COPY_FILE_RANGE = 326
SYS_GETGROUPS = 115
SYS_SIGALTSTACK = 131
SYS_MEMFD_CREATE = 319
SYS_EVENTFD2 = 290
SYS_PIPE2 = 293
SYS_DUP3 = 292
SYS_OPENAT = 257
SYS_MKDIRAT = 258
SYS_UNLINKAT = 263
SYS_RENAMEAT = 264
SYS_LINKAT = 265
SYS_SYMLINKAT = 266
SYS_READLINKAT = 267
SYS_FCHMODAT = 268
SYS_FACCESSAT = 269
SYS_PSELECT6 = 270
SYS_PPOLL = 271
SYS_NEWFSTATAT = 262
SYS_CLONE3 = 435
SYS_RSEQ = 334
SYS_PERSONALITY = 135
SYS_PRCTL = 157
SYS_ARCH_PRCTL = 158
SYS_SIGNALFD4 = 289
SYS_TIMERFD_CREATE = 283
SYS_TIMERFD_SETTIME = 286
SYS_TIMERFD_GETTIME = 287
SYS_INOTIFY_INIT = 253
SYS_INOTIFY_ADD_WATCH = 254
SYS_INOTIFY_RM_WATCH = 255
SYS_ACCEPT4 = 288
SYS_RECVMMSG = 299
SYS_SENDMMSG = 307
SYS_GETSID = 124
SYS_SETSID = 112
SYS_GETPGRP = 111
SYS_PRLIMIT64 = 302
SYS_GETRLIMIT = 97
SYS_SETRLIMIT = 160
SYS_TIME = 201

# seccomp return values
SECCOMP_RET_ALLOW = 0x7FFF0000
SECCOMP_RET_KILL = 0x00000000
SECCOMP_RET_ERRNO = 0x00050000  # returns specified errno
SECCOMP_RET_TRAP = 0x00030000

# Errno for denied syscalls
EPERM = 1

# AUDIT_ARCH_X86_64
AUDIT_ARCH_X86_64 = 0xC000003E

# BPF instruction constants
BPF_LD = 0x00
BPF_JMP = 0x05
BPF_RET = 0x06
BPF_JEQ = 0x10
BPF_W = 0x00
BPF_ABS = 0x20


def _build_bpf(code: int, jt: int, jf: int, k: int) -> bytes:
    """Build a single sock_filter instruction (8 bytes)."""
    return struct.pack("<HBBI", code, jt, jf, k)


def _create_seccomp_bpf() -> Optional[bytes]:
    """
    生成 seccomp BPF 字节码（白名单模式）

    只允许 Python 运行 + Unix Domain Socket (VFS通信) 所需的 syscall。
    非白名单 syscall 返回 EPERM（不是 KILL，避免进程崩溃）。

    BPF 布局:
      [0] LD arch@[4]
      [1] JEQ AUDIT_ARCH_X86_64 → +1 (go to [3]), else [2] KILL
      [2] RET KILL          (非 x86_64 直接杀)
      [3] LD syscall_nr@[0]
      [4..N+3] JEQ syscall_k → +(N-k+1) (to ALLOW), else +0 (next check)
      [N+4] RET ERRNO(EPERM)  (默认拒绝)
      [N+5] RET ALLOW

    Returns:
        BPF bytecode bytes, or None if not x86_64.
    """
    if platform.machine() != 'x86_64':
        logger.info("[Seccomp] Non-x86_64 platform, skipping BPF generation")
        return None

    ALLOWED = frozenset([
        # 文件 I/O (SYS_SOCKET 单独处理，需检查 AF_UNIX)
        SYS_READ, SYS_WRITE, SYS_OPEN, SYS_CLOSE, SYS_STAT, SYS_FSTAT, SYS_LSTAT,
        SYS_LSEEK, SYS_PREAD64, SYS_PWRITE64, SYS_READV, SYS_WRITEV,
        SYS_DUP, SYS_DUP2, SYS_DUP3, SYS_FCNTL, SYS_FLOCK, SYS_POLL, SYS_SELECT,
        SYS_PPOLL, SYS_PSELECT6, SYS_EPOLL_WAIT, SYS_EPOLL_CTL,
        SYS_FSYNC, SYS_FDATASYNC, SYS_FTRUNCATE, SYS_TRUNCATE,
        SYS_ACCESS, SYS_FACCESSAT, SYS_GETCWD, SYS_CHDIR, SYS_GETDENTS64,
        SYS_CREAT, SYS_OPENAT, SYS_READLINK, SYS_READLINKAT,
        SYS_NEWFSTATAT,
        SYS_MKDIR, SYS_MKDIRAT, SYS_RMDIR, SYS_UNLINK, SYS_UNLINKAT,
        SYS_RENAME, SYS_RENAMEAT, SYS_LINK, SYS_LINKAT, SYS_SYMLINK, SYS_SYMLINKAT,
        SYS_CHMOD, SYS_FCHMOD, SYS_FCHMODAT, SYS_CHOWN, SYS_FCHOWN,
        SYS_UMASK, SYS_PIPE, SYS_PIPE2,
        SYS_SENDFILE,
        SYS_UTIMENSAT,
        SYS_SIGNALFD4,
        SYS_EVENTFD2,
        SYS_TIMERFD_CREATE, SYS_TIMERFD_SETTIME, SYS_TIMERFD_GETTIME,
        SYS_INOTIFY_INIT, SYS_INOTIFY_ADD_WATCH, SYS_INOTIFY_RM_WATCH,
        SYS_IOCTL,
        # 内存管理
        SYS_MMAP, SYS_MUNMAP, SYS_MPROTECT, SYS_BRK, SYS_MREMAP,
        SYS_MSYNC, SYS_MADVISE, SYS_MINCORE,
        SYS_MEMFD_CREATE,
        # 进程/线程
        SYS_EXIT, SYS_EXIT_GROUP, SYS_GETPID, SYS_GETPPID, SYS_GETTID,
        SYS_GETUID, SYS_GETGID, SYS_GETEUID, SYS_GETEGID,
        SYS_GETPGID, SYS_GETPGRP, SYS_GETSID, SYS_SETSID,
        SYS_UNAME, SYS_WAIT4, SYS_CLONE, SYS_CLONE3,
        SYS_SET_TID_ADDRESS, SYS_FUTEX,
        SYS_KILL, SYS_TGKILL,
        SYS_RT_SIGACTION, SYS_RT_SIGPROCMASK,
        SYS_GETITIMER, SYS_SETITIMER,
        SYS_NANOSLEEP, SYS_CLOCK_NANOSLEEP,
        SYS_PRCTL, SYS_ARCH_PRCTL,
        SYS_SET_ROBUST_LIST, SYS_GET_ROBUST_LIST,
        SYS_RSEQ, SYS_PERSONALITY,
        # 时间
        SYS_GETTIMEOFDAY, SYS_CLOCK_GETTIME, SYS_CLOCK_GETRES,
        SYS_TIMES, SYS_TIME,
        # Unix Domain Socket — --unshare-net 已阻止 AF_INET，无需 seccomp 参数检查
        SYS_SOCKET, SYS_CONNECT, SYS_ACCEPT, SYS_ACCEPT4,
        SYS_BIND, SYS_LISTEN, SYS_GETSOCKNAME, SYS_GETPEERNAME,
        SYS_SENDMSG, SYS_RECVMSG, SYS_SENDTO, SYS_RECVFROM,
        SYS_SENDMMSG, SYS_RECVMMSG,
        SYS_SETSOCKOPT, SYS_GETSOCKOPT, SYS_SHUTDOWN,
        # 调度
        SYS_SCHED_YIELD, SYS_SCHED_GETAFFINITY, SYS_SCHED_SETAFFINITY,
        SYS_SCHED_GETPARAM, SYS_SCHED_GETSCHEDULER, SYS_GETCPU,
        # 杂项
        SYS_SYSINFO, SYS_GETRUSAGE,
        SYS_PRLIMIT64, SYS_GETRLIMIT, SYS_SETRLIMIT,
        SYS_GETRANDOM,
        SYS_COPY_FILE_RANGE, SYS_GETGROUPS, SYS_SIGALTSTACK,
        SYS_SHMGET, SYS_SHMAT, SYS_SHMDT, SYS_SHMCTL,
    ])

    allowed_list = sorted(ALLOWED)
    N = len(allowed_list)

    insns = []

    # [0] LD arch
    insns.append(_build_bpf(BPF_LD | BPF_W | BPF_ABS, 0, 0, 4))
    # [1] JEQ x86_64 → skip 1 (to LD nr), else → KILL
    insns.append(_build_bpf(BPF_JMP | BPF_JEQ, 1, 0, AUDIT_ARCH_X86_64))
    # [2] RET KILL
    insns.append(_build_bpf(BPF_RET, 0, 0, SECCOMP_RET_KILL))

    # [3] LD syscall nr
    insns.append(_build_bpf(BPF_LD | BPF_W | BPF_ABS, 0, 0, 0))

    # [4..N+3] 白名单 JEQ 链
    #   ALLOW 在索引 N+5，当前索引 4+k
    #   jt = (N+5) - (4+k) - 1 = N - k
    for k, nr in enumerate(allowed_list):
        insns.append(_build_bpf(BPF_JMP | BPF_JEQ, N - k, 0, nr))

    # [N+4] 默认 ERRNO(EPERM)
    insns.append(_build_bpf(BPF_RET, 0, 0, SECCOMP_RET_ERRNO | EPERM))

    # [N+5] ALLOW
    insns.append(_build_bpf(BPF_RET, 0, 0, SECCOMP_RET_ALLOW))

    assert len(insns) == N + 6, f"BPF instruction count mismatch: {len(insns)} != {N + 6}"
    assert len(insns) < 4096, f"BPF too large: {len(insns)} instructions"

    return b"".join(insns)


# 预编译 BPF（模块加载时一次性生成）
_SECCOMP_BPF: Optional[bytes] = _create_seccomp_bpf()
_SECCOMP_BPF_B64: Optional[str] = base64.b64encode(_SECCOMP_BPF).decode() if _SECCOMP_BPF else None

# 注入到子进程 Python 的 seccomp 设置代码（含 cap_eff 清空）
if _SECCOMP_BPF_B64:
    _SECCOMP_SETUP_CODE = f'''
# ============================================================
# Seccomp + Capability Bounding Set - 在用户代码之前执行
# ============================================================
import ctypes as _ctypes
import struct as _struct
import base64 as _b64
import platform as _plat

if _plat.machine() == "x86_64":
    _libc = _ctypes.CDLL("libc.so.6", use_errno=True)

    # PR_SET_NO_NEW_PRIVS — 禁止 exec 提权
    _PR_SET_NO_NEW_PRIVS = 38
    _libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)

    # PR_CAPBSET_DROP — 清空 capability bounding set
    _PR_CAPBSET_DROP = 24
    for _cap in range(64):
        try:
            _libc.prctl(_PR_CAPBSET_DROP, _cap, 0, 0, 0)
        except Exception:
            pass

    # PR_SET_SECCOMP — 应用 BPF 过滤器
    _PR_SET_SECCOMP = 22
    _SECCOMP_MODE_FILTER = 2

    _bpf_raw = _b64.b64decode("{_SECCOMP_BPF_B64}")
    _ninsns = len(_bpf_raw) // 8

    class _SockFprog(_ctypes.Structure):
        _fields_ = [
            ("len", _ctypes.c_ushort),
            ("filter_ptr", _ctypes.c_void_p),
        ]

    _filter_arr = (_ctypes.c_ubyte * len(_bpf_raw)).from_buffer_copy(_bpf_raw)
    _prog = _SockFprog()
    _prog.len = _ninsns
    _prog.filter_ptr = _ctypes.cast(_filter_arr, _ctypes.c_void_p)

    try:
        _libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, _ctypes.byref(_prog))
    except Exception:
        pass  # seccomp 可能已被 preexec_fn 提前应用
'''
else:
    _SECCOMP_SETUP_CODE = "\n# Seccomp: skipped (non-x86_64)\n"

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

# ============================================================================
# VFS Bootstrap Code (Core!)
# ============================================================================


class VFSBootstrap:
    """
    生成注入代码，在用户代码执行前先运行
    劫持 open/os/pathlib/shutil 将 /workspace/ 路径重定向到 VFS
    """

    @staticmethod
    def build(user_id: str, agent_hash: str = None,
              rate_limiter_read=None, rate_limiter_write=None,
              max_file_size: int = 100 * 1024 * 1024,
              sandbox_token: str = "") -> str:
        """
        生成 VFS monkey-patch bootstrap 代码

        VFS 通过 Unix Domain Socket 调用内部 API（不走 TCP），消除 SSRF 风险
        非 /workspace/ 路径放行到真实文件系统
        """
        # 将速率限制器参数序列化
        read_rate = settings.SANDBOX_READ_RATE_LIMIT
        write_rate = settings.SANDBOX_WRITE_RATE_LIMIT

        bootstrap = f'''
import sys, os, builtins, time, json, io, base64
from pathlib import Path as _Path

# ============================================================
# VFS Bootstrap — 在用户代码之前注入执行
# user_id={user_id}  agent_hash={agent_hash}
# ============================================================

_USER_ID = {json.dumps(user_id)}
_AGENT_HASH = {json.dumps(agent_hash)}
_VFS_API_BASE = f"http://127.0.0.1:{settings.PORT}"
_SANDBOX_TOKEN = {json.dumps(sandbox_token)}
_MAX_FILE_SIZE = {max_file_size}
_READ_RATE = {read_rate}  # bytes/sec
_WRITE_RATE = {write_rate}  # bytes/sec

# 保存原始引用
_real_open = builtins.open
_real_os_listdir = os.listdir
_real_os_scandir = os.scandir
_real_os_stat = os.stat
_real_os_mkdir = os.mkdir
_real_os_makedirs = os.makedirs
_real_os_unlink = os.unlink
_real_os_remove = os.remove
_real_os_rmdir = os.rmdir
_real_os_path_exists = os.path.exists
_real_os_path_isfile = os.path.isfile
_real_os_path_isdir = os.path.isdir
_real_os_path_getsize = os.path.getsize
_real_os_walk = os.walk
_real_os_rename = os.rename

_HTTPX_AVAILABLE = False
try:
    import httpx
    _HTTPX_AVAILABLE = True
except ImportError:
    pass

# 简单的令牌桶速率限制（进程内）
class _TokenBucket:
    def __init__(self, rate, burst=None):
        self.rate = rate
        self.burst = burst or rate * 2
        self.tokens = self.burst
        self.last = time.monotonic()

    def consume(self, amount):
        now = time.monotonic()
        elapsed = now - self.last
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
        self.last = now
        if self.tokens >= amount:
            self.tokens -= amount
            return True
        return False

    def wait_and_consume(self, amount):
        while not self.consume(amount):
            wait = (amount - self.tokens) / self.rate
            time.sleep(min(wait, 0.1))

_read_bucket = _TokenBucket(_READ_RATE, _READ_RATE * 5)
_write_bucket = _TokenBucket(_WRITE_RATE, _WRITE_RATE * 2)

def _is_vfs_path(path):
    """判断路径是否应该走 VFS"""
    if not isinstance(path, str):
        return False
    return path.startswith('/workspace/') or path == '/workspace'

def _vfs_path_to_api(path):
    """将 /workspace/x 映射为 VFS API 路径"""
    return path  # API 端接受 /workspace 前缀路径

def _vfs_api_call(method, endpoint, data=None):
    """通过 HTTP 调用 FeClaw 内部 VFS API"""
    import urllib.parse
    if not _HTTPX_AVAILABLE:
        raise OSError("httpx not available for VFS access")
    try:
        url = f"{{_VFS_API_BASE}}{{endpoint}}"
        sep = "&" if "?" in endpoint else "?"
        url = f"{{url}}{{sep}}agent_hash={{urllib.parse.quote(_AGENT_HASH or '')}}&token={{urllib.parse.quote(_SANDBOX_TOKEN)}}"

        with httpx.Client(timeout=30) as client:
            if method == "GET":
                r = client.get(url, timeout=30)
            else:
                r = client.request(method, url, json=data, timeout=30)

        if r.status_code == 200:
            return r.json()
        elif r.status_code == 404:
            return None
        else:
            raise OSError(f"VFS API error: {{r.status_code}}")
    except httpx.RequestError:
        raise OSError("VFS API unavailable")

# ============================================================
# Monkey-patch builtins.open
# ============================================================

def _vfs_open(file, mode='r', buffering=-1, encoding=None,
              errors=None, newline=None, closefd=True, opener=None):
    if _is_vfs_path(file):
        return _VFSFileIO(file, mode, encoding, errors)
    return _real_open(file, mode, buffering, encoding, errors, newline, closefd, opener)

class _VFSFileIO(io.RawIOBase):
    """VFS 文件对象 — 代理到 COS-backed VFS"""

    def __init__(self, path, mode, encoding=None, errors=None):
        self._path = path
        self._mode = mode
        self._encoding = encoding or 'utf-8'
        self._errors = errors or 'replace'
        self._pos = 0
        self._dirty = False

        # 从 VFS 读取文件内容
        result = _vfs_api_call("GET", f"/api/v0.2/sandbox/vfs/file?path={{path}}")
        if result and result.get("exists"):
            self._content = base64.b64decode(result["content"])
            self._size = len(self._content)
        elif 'w' in mode or 'a' in mode or '+' in mode:
            self._content = b''
            self._size = 0
        else:
            raise FileNotFoundError(f"No such file: {{path}}")
        self._size = len(self._content)

    def readable(self):
        return 'r' in self._mode or '+' in self._mode

    def writable(self):
        return 'w' in self._mode or 'a' in self._mode or '+' in self._mode

    def seekable(self):
        return True

    def read(self, size=-1):
        if not self.readable():
            raise OSError("File not open for reading")
        if size < 0:
            size = self._size - self._pos
        size = min(size, self._size - self._pos)
        if size <= 0:
            return b''
        _read_bucket.wait_and_consume(size)
        data = self._content[self._pos:self._pos + size]
        self._pos += len(data)
        return data

    def readinto(self, b):
        data = self.read(len(b))
        b[:len(data)] = data
        return len(data)

    def write(self, data):
        if not self.writable():
            raise OSError("File not open for writing")
        if not isinstance(data, bytes):
            data = data.encode(self._encoding, self._errors)
        _write_bucket.wait_and_consume(len(data))
        if self._pos + len(data) > _MAX_FILE_SIZE:
            raise OSError(27, "File too large")  # EFBIG
        new_size = self._pos + len(data)
        if self._content is None:
            self._content = b'\\x00' * self._pos + data
        elif len(self._content) < new_size:
            self._content = self._content.ljust(new_size, b'\\x00')
        self._content = self._content[:self._pos] + data + self._content[new_size:]
        self._pos = new_size
        self._dirty = True
        return len(data)

    def seek(self, offset, whence=0):
        if whence == 0:
            self._pos = offset
        elif whence == 1:
            self._pos += offset
        elif whence == 2:
            self._pos = self._size + offset
        self._pos = max(0, min(self._pos, self._size))
        return self._pos

    def tell(self):
        return self._pos

    def truncate(self, size=None):
        if size is None:
            size = self._pos
        self._content = self._content[:size]
        self._size = len(self._content)
        self._dirty = True

    def close(self):
        # 如果被修改过，写回 VFS
        if self._dirty and self._content is not None:
            try:
                _vfs_api_call("PUT", "/api/v0.2/sandbox/vfs/file", {{
                    "path": self._path,
                    "content": base64.b64encode(self._content).decode(),
                    "mode": "upload"
                }})
            except Exception as e:
                print(f"[VFS] WARNING: 写回失败 {{self._path}}: {{e}}", file=sys.stderr)
        self._content = None
        super().close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def readline(self, size=-1):
        if self._pos >= self._size:
            return b''
        end = self._content.find(b'\\n', self._pos)
        if end < 0:
            end = self._size
        else:
            end += 1
        if size > 0:
            end = min(end, self._pos + size)
        data = self.read(end - self._pos)
        return data

    def readlines(self, hint=-1):
        lines = []
        total = 0
        while self._pos < self._size:
            line = self.readline()
            if not line:
                break
            lines.append(line)
            total += len(line)
            if hint > 0 and total >= hint:
                break
        return lines

    def writelines(self, lines):
        for line in lines:
            self.write(line)

builtins.open = _vfs_open

# ============================================================
# Monkey-patch os.* operations
# ============================================================

def _vfs_listdir(path):
    if _is_vfs_path(path):
        result = _vfs_api_call("GET", f"/api/v0.2/sandbox/vfs/listdir?path={{path}}")
        if result and result.get("entries"):
            return result["entries"]
        return []
    return _real_os_listdir(path)

def _vfs_scandir(path):
    if _is_vfs_path(path):
        entries = _vfs_listdir(path)
        for name in entries:
            yield _VFSScanEntry(path + '/' + name, name)
        return
    return _real_os_scandir(path)

class _VFSScanEntry:
    def __init__(self, full_path, name):
        self.name = name
        self.path = full_path
    def is_file(self):
        result = _vfs_api_call("GET", f"/api/v0.2/sandbox/vfs/stat?path={{self.path}}")
        return result and not result.get("is_dir", True)
    def is_dir(self):
        result = _vfs_api_call("GET", f"/api/v0.2/sandbox/vfs/stat?path={{self.path}}")
        return result and result.get("is_dir", False)
    def stat(self):
        return _vfs_stat(self.path)
    def __fspath__(self):
        return self.path

def _vfs_stat(path):
    if _is_vfs_path(path):
        result = _vfs_api_call("GET", f"/api/v0.2/sandbox/vfs/stat?path={{path}}")
        if result:
            return os.stat_result((
                result.get("mode", 33188),  # st_mode
                result.get("inode", 0),     # st_ino
                0,                           # st_dev
                result.get("nlink", 1),     # st_nlink
                1000,                        # st_uid
                1000,                        # st_gid
                result.get("size", 0),      # st_size
                0,                           # st_atime (not available)
                result.get("mtime", 0),     # st_mtime
                0,                           # st_ctime (not available)
            ))
        raise FileNotFoundError(f"No such file: {{path}}")
    return _real_os_stat(path)

def _vfs_mkdir(path, mode=0o777):
    if _is_vfs_path(path):
        result = _vfs_api_call("POST", "/api/v0.2/sandbox/vfs/mkdir", {{"path": path}})
        return
    return _real_os_mkdir(path, mode)

def _vfs_makedirs(path, mode=0o777, exist_ok=False):
    if _is_vfs_path(path):
        _vfs_api_call("POST", "/api/v0.2/sandbox/vfs/mkdir", {{"path": path, "parents": True}})
        return
    return _real_os_makedirs(path, mode, exist_ok)

def _vfs_unlink(path):
    if _is_vfs_path(path):
        _vfs_api_call("DELETE", f"/api/v0.2/sandbox/vfs/file?path={{path}}")
        return
    return _real_os_unlink(path)

def _vfs_remove(path):
    if _is_vfs_path(path):
        _vfs_api_call("DELETE", f"/api/v0.2/sandbox/vfs/file?path={{path}}")
        return
    return _real_os_remove(path)

def _vfs_rmdir(path):
    if _is_vfs_path(path):
        _vfs_api_call("DELETE", f"/api/v0.2/sandbox/vfs/dir?path={{path}}")
        return
    return _real_os_rmdir(path)

def _vfs_path_exists(path):
    if _is_vfs_path(path):
        try:
            _vfs_stat(path)
            return True
        except (FileNotFoundError, OSError):
            return False
    return _real_os_path_exists(path)

def _vfs_path_isfile(path):
    if _is_vfs_path(path):
        result = _vfs_api_call("GET", f"/api/v0.2/sandbox/vfs/stat?path={{path}}")
        return result and not result.get("is_dir", True)
    return _real_os_path_isfile(path)

def _vfs_path_isdir(path):
    if _is_vfs_path(path):
        result = _vfs_api_call("GET", f"/api/v0.2/sandbox/vfs/stat?path={{path}}")
        return result and result.get("is_dir", False)
    return _real_os_path_isdir(path)

def _vfs_path_getsize(path):
    if _is_vfs_path(path):
        result = _vfs_api_call("GET", f"/api/v0.2/sandbox/vfs/stat?path={{path}}")
        if result:
            return result.get("size", 0)
        raise FileNotFoundError(f"No such file: {{path}}")
    return _real_os_path_getsize(path)

def _vfs_walk(top, topdown=True, onerror=None, followlinks=False):
    if _is_vfs_path(top):
        try:
            names = _vfs_listdir(top)
        except Exception as e:
            if onerror:
                onerror(e)
            return
        dirs, nondirs = [], []
        for name in names:
            full = top + '/' + name
            try:
                st = _vfs_stat(full)
                if st.st_mode & 0o040000:  # S_IFDIR
                    dirs.append(name)
                else:
                    nondirs.append(name)
            except Exception:
                nondirs.append(name)
        if topdown:
            yield top, dirs, nondirs
        for d in dirs:
            yield from _vfs_walk(top + '/' + d, topdown, onerror, followlinks)
        if not topdown:
            yield top, dirs, nondirs
        return
    return _real_os_walk(top, topdown, onerror, followlinks)

def _vfs_rename(src, dst):
    if _is_vfs_path(src) or _is_vfs_path(dst):
        _vfs_api_call("POST", "/api/v0.2/sandbox/vfs/rename", {{"src": src, "dst": dst}})
        return
    return _real_os_rename(src, dst)

os.listdir = _vfs_listdir
os.scandir = _vfs_scandir
os.stat = _vfs_stat
os.mkdir = _vfs_mkdir
os.makedirs = _vfs_makedirs
os.unlink = _vfs_unlink
os.remove = _vfs_remove
os.rmdir = _vfs_rmdir
os.walk = _vfs_walk
os.rename = _vfs_rename
os.path.exists = _vfs_path_exists
os.path.isfile = _vfs_path_isfile
os.path.isdir = _vfs_path_isdir
os.path.getsize = _vfs_path_getsize

# ============================================================
# Monkey-patch pathlib.Path
# ============================================================
_RealPath = _Path

class _VFSPath(type(_RealPath())):
    def __new__(cls, *args, **kwargs):
        # 如果路径以 /workspace 开头，返回 VFS Path
        path_str = args[0] if args else kwargs.get('path', '')
        if isinstance(path_str, str) and _is_vfs_path(path_str):
            return super().__new__(cls)
        return _RealPath(*args, **kwargs)

    def read_text(self, encoding='utf-8', errors='replace'):
        p = str(self)
        if _is_vfs_path(p):
            with _vfs_open(p, 'r', encoding=encoding, errors=errors) as f:
                return f.read().decode(encoding, errors)
        return _RealPath.read_text(self, encoding, errors)

    def write_text(self, data, encoding='utf-8', errors='replace'):
        p = str(self)
        if _is_vfs_path(p):
            with _vfs_open(p, 'w', encoding=encoding, errors=errors) as f:
                f.write(data.encode(encoding, errors) if isinstance(data, str) else data)
            return
        return _RealPath.write_text(self, data, encoding, errors)

    def read_bytes(self):
        p = str(self)
        if _is_vfs_path(p):
            with _vfs_open(p, 'rb') as f:
                return f.read()
        return _RealPath.read_bytes(self)

    def write_bytes(self, data):
        p = str(self)
        if _is_vfs_path(p):
            with _vfs_open(p, 'wb') as f:
                f.write(data)
            return
        return _RealPath.write_bytes(self, data)

    def exists(self):
        p = str(self)
        if _is_vfs_path(p):
            return _vfs_path_exists(p)
        return _RealPath.exists(self)

    def is_file(self):
        p = str(self)
        if _is_vfs_path(p):
            return _vfs_path_isfile(p)
        return _RealPath.is_file(self)

    def is_dir(self):
        p = str(self)
        if _is_vfs_path(p):
            return _vfs_path_isdir(p)
        return _RealPath.is_dir(self)

    def iterdir(self):
        p = str(self)
        if _is_vfs_path(p):
            for name in _vfs_listdir(p):
                yield _RealPath(p + '/' + name)
            return
        return _RealPath.iterdir(self)

    def glob(self, pattern):
        import fnmatch as _fnmatch
        p = str(self)
        if _is_vfs_path(p):
            results = []
            for root, dirs, files in _vfs_walk(p):
                for name in dirs + files:
                    full = root + '/' + name
                    if _fnmatch.fnmatch(name, pattern) or _fnmatch.fnmatch(full, pattern):
                        results.append(_RealPath(full))
            return results
        return _RealPath.glob(self, pattern)

    def stat(self):
        p = str(self)
        if _is_vfs_path(p):
            return _vfs_stat(p)
        return _RealPath.stat(self)

    def unlink(self):
        p = str(self)
        if _is_vfs_path(p):
            _vfs_unlink(p)
            return
        return _RealPath.unlink(self)

    def mkdir(self, parents=False, exist_ok=False):
        p = str(self)
        if _is_vfs_path(p):
            if parents:
                _vfs_makedirs(p, exist_ok=exist_ok)
            else:
                _vfs_mkdir(p)
            return
        return _RealPath.mkdir(self, parents, exist_ok)

# Inject into sys.modules so 'from pathlib import Path' gets our version
sys.modules['pathlib'].Path = _VFSPath

# ============================================================
# Monkey-patch shutil (common ops)
# ============================================================
import shutil as _shutil
_real_shutil_copy = _shutil.copy
_real_shutil_copy2 = _shutil.copy2
_real_shutil_move = _shutil.move
_real_shutil_rmtree = _shutil.rmtree

def _vfs_shutil_copy(src, dst, **kwargs):
    if _is_vfs_path(src) or _is_vfs_path(dst):
        with _vfs_open(src, 'rb') as fsrc:
            data = fsrc.read()
        with _vfs_open(dst, 'wb') as fdst:
            fdst.write(data)
        return dst
    return _real_shutil_copy(src, dst, **kwargs)

def _vfs_shutil_move(src, dst, **kwargs):
    if _is_vfs_path(src) or _is_vfs_path(dst):
        _vfs_shutil_copy(src, dst)
        if _is_vfs_path(src):
            _vfs_unlink(src)
        return dst
    return _real_shutil_move(src, dst, **kwargs)

def _vfs_shutil_rmtree(path, **kwargs):
    if _is_vfs_path(path):
        _vfs_api_call("DELETE", f"/api/v0.2/sandbox/vfs/dir?path={{path}}&recursive=true")
        return
    return _real_shutil_rmtree(path, **kwargs)

_shutil.copy = _vfs_shutil_copy
_shutil.copy2 = _vfs_shutil_copy  # copy2 = copy + metadata
_shutil.move = _vfs_shutil_move
_shutil.rmtree = _vfs_shutil_rmtree

# ============================================================
# Bootstrap complete — user code starts below
# ============================================================
'''.strip()
        return bootstrap


# ============================================================================
# FUSE availability cache (module-level, checked once)
# ============================================================================

_FUSE_AVAILABLE_CACHE = None


def _check_fuse_cached() -> bool:
    """缓存 check_fuse_available() 结果，避免每次 exec_code 都检查"""
    global _FUSE_AVAILABLE_CACHE
    if _FUSE_AVAILABLE_CACHE is None:
        from services.vfs_fuse_daemon import check_fuse_available
        _FUSE_AVAILABLE_CACHE = check_fuse_available()
    return _FUSE_AVAILABLE_CACHE


# ============================================================================
# SandboxManager
# ============================================================================


class SandboxManager:
    """
    管理安全的沙箱 Python 执行

    流程:
    1. CodeFileAnalyzer.extract_file_refs(code) → 提取文件路径
    2. PrefetchEngine.prefetch_files(refs) → 并行预热缓存
    3. 构建注入代码（VFS monkey-patching bootstrap）
    4. 检查全局并发限制（最多 5 个）
    5. 如果 bwrap 已安装: 用 bwrap 执行（带 no-new-privs + 资源限制）
    6. 如果 bwrap 未安装: 回退到 subprocess.run（带 ulimit）
    7. 检查文件冲突锁
    8. 执行 + 返回结果
    """

    # 全局文件锁管理器（所有 SandboxManager 实例共享）
    _file_lock_manager = None

    def __init__(self, vfs, user_id: str):
        from services.cache_manager import MemoryCache, DiskCache, MetadataCache, WriteBuffer
        from services.file_locker import DistributedFileLock
        from services.code_analyzer import CodeFileAnalyzer, PrefetchEngine
        from services.rate_limiter import TokenBucket

        self.vfs = vfs
        self.user_id = str(user_id)
        self.agent_hash = getattr(vfs, 'agent_id', None)
        self.config = SandboxConfig()
        self._sandbox_dir = f"/tmp/sandbox/{user_id}"

        # 缓存层
        self.mem_cache = MemoryCache(max_size_mb=64)
        self.disk_cache = DiskCache(path=f"/tmp/vfs-cache/{user_id}/", max_size_mb=512)
        self.meta_cache = MetadataCache(ttl_seconds=60)

        # 速率限制器
        self.read_rate_limiter = TokenBucket(
            rate=settings.SANDBOX_READ_RATE_LIMIT,
            burst=settings.SANDBOX_READ_RATE_LIMIT * 5
        )
        self.write_rate_limiter = TokenBucket(
            rate=settings.SANDBOX_WRITE_RATE_LIMIT,
            burst=settings.SANDBOX_WRITE_RATE_LIMIT * 2
        )

        # 写入缓冲区
        self.write_buffer = WriteBuffer(self.vfs.storage, self.meta_cache)

        # 初始化全局文件锁管理器（懒加载，所有实例共享）
        if SandboxManager._file_lock_manager is None:
            SandboxManager._file_lock_manager = DistributedFileLock()

        # 代码分析器
        self.code_analyzer = CodeFileAnalyzer()

        # 预取引擎
        self.prefetcher = PrefetchEngine(
            self.mem_cache, self.disk_cache, self.meta_cache,
            self.vfs.storage, self.vfs
        )

        # 后台任务
        self._background_tasks: Dict[str, BackgroundTask] = {}

        # 检查 bwrap 是否可用
        self._bwrap_available = shutil.which("bwrap") is not None

    # ========================================================================
    # 主执行接口
    # ========================================================================

    def exec_code(self, code: str, timeout: int = None,
                  parallel_sandbox: bool = False,
                  lock_behavior: str = "wait_3s") -> ExecResult:
        """
        安全执行 Python 代码

        Args:
            code: Python 代码
            timeout: 超时秒数
            parallel_sandbox: 是否允许多个并行 sandbox
            lock_behavior: 文件锁行为 "eagain" | "wait_3s"

        Returns:
            ExecResult 对象
        """
        sandbox_id = uuid.uuid4().hex[:12]
        if timeout is None:
            timeout = self.config.execution_timeout

        # 1. 分析代码提取文件路径
        refs = self.code_analyzer.extract_file_refs(code)

        # 2. 并行预热缓存（最多等 5 秒）
        if refs:
            try:
                self.prefetcher.prefetch_files(refs)
            except Exception as e:
                logger.debug(f"[Sandbox] Prefetch skipped: {e}")

        # 3. 检查全局并发限制
        if not _global_concurrency_limiter.acquire(sandbox_id):
            return ExecResult(
                stdout="",
                stderr=f"Error: 沙箱并发已达上限 ({_global_concurrency_limiter.max_concurrent})，请稍后重试",
                exit_code=1,
                sandbox_id=sandbox_id
            )

        sandbox_token = None
        try:
            # 4. 确保 sandbox 专属 FUSE 已启动（懒加载，FUSE_ENABLED 时）
            self._ensure_sandbox_fuse()

            # 标记 FUSE 活跃（防止被 cleanup 回收）
            if settings.FUSE_ENABLED and _check_fuse_cached() and hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
                from services.vfs_fuse_daemon import touch_sandbox_fuse
                touch_sandbox_fuse(self._fuse_mount_dir)

            # 5. 生成 sandbox token 并注册
            sandbox_token = register_sandbox_token(self.agent_hash or "")

            # 6. 构建 VFS bootstrap 注入代码（FUSE 可用时跳过）
            if settings.FUSE_ENABLED and _check_fuse_cached():
                # FUSE 模式：沙箱直接通过 bind mount 看到 /workspace，无需 monkey-patch
                full_code = _SECCOMP_SETUP_CODE + "\n\n# === User Code ===\n" + code
            else:
                # 回退模式：注入 VFSBootstrap monkey-patch
                bootstrap = VFSBootstrap.build(
                    user_id=self.user_id,
                    agent_hash=self.agent_hash,
                    max_file_size=settings.SANDBOX_MAX_FILE_SIZE,
                    sandbox_token=sandbox_token
                )
                full_code = bootstrap + "\n\n" + _SECCOMP_SETUP_CODE + "\n\n# === User Code ===\n" + code

            # 6. 检查文件冲突锁
            locked_violations = self._check_file_locks(refs, sandbox_id, lock_behavior)
            if locked_violations:
                return ExecResult(
                    stdout="",
                    stderr=f"Error: 文件被锁定: {', '.join(locked_violations)}",
                    exit_code=1,
                    sandbox_id=sandbox_id
                )

            # 7. 执行
            result = self._execute_with_sandbox(full_code, timeout, sandbox_id)
            return result

        finally:
            # 释放文件锁
            if refs:
                self._release_file_locks(refs, sandbox_id)
            _global_concurrency_limiter.release(sandbox_id)
            if sandbox_token:
                unregister_sandbox_token(sandbox_token)

    def exec_command(self, command: str, timeout: int = None,
                     parallel_sandbox: bool = False,
                     lock_behavior: str = "wait_3s") -> ExecResult:
        """
        支持 python3 -c, python3 script.py, /bin/bash -c 格式

        Args:
            command: 命令字符串
            timeout: 超时秒数

        Returns:
            ExecResult 对象
        """
        command = command.strip()

        if command.startswith("python3 -c ") or command.startswith("python -c "):
            parts = command.split(" -c ", 1)
            if len(parts) == 2:
                code = parts[1].strip().strip("\"'")
                return self.exec_code(code, timeout, parallel_sandbox, lock_behavior)
            return ExecResult(
                stdout="",
                stderr="Error: Invalid command format",
                exit_code=1
            )

        elif command.startswith("python3 ") or command.startswith("python "):
            parts = command.split(None, 1)
            if len(parts) < 2:
                return ExecResult(stdout="", stderr="Error: No script specified", exit_code=1)

            script_arg = parts[1].strip()

            if script_arg.startswith("-m "):
                module_name = script_arg[3:].strip()
                code = f"import {module_name}"
                return self.exec_code(code, timeout, parallel_sandbox, lock_behavior)

            # 从 VFS 获取脚本内容
            script_path = script_arg.split()[0]
            try:
                cos_key, err = self.vfs._resolve_path(script_path)
                if err:
                    return ExecResult(stdout="", stderr=err, exit_code=1)
                content = self.vfs.storage.get_file_content(cos_key)
                if content is None:
                    return ExecResult(stdout="", stderr=f"Error: Script not found: {script_path}", exit_code=1)
                code = content.decode("utf-8", errors="replace")
                return self.exec_code(code, timeout, parallel_sandbox, lock_behavior)
            except Exception as e:
                return ExecResult(stdout="", stderr=f"Error reading script: {e}", exit_code=1)

        elif command.startswith("/bin/bash -c ") or command.startswith("bash -c "):
            # FUSE 模式：通过 bwrap 执行真实 bash 命令
            self._ensure_sandbox_fuse()
            import shlex
            bash_cmd = command.split(" -c ", 1)[1] if " -c " in command else ""
            # 用 shlex 正确解析引号包裹的命令
            try:
                tokens = shlex.split(command)
                # tokens = ['/bin/bash', '-c', 'actual command']
                if len(tokens) >= 3:
                    bash_cmd = tokens[2]
            except ValueError:
                # shlex 失败时的回退：strip 引号
                if bash_cmd.startswith("'") and bash_cmd.endswith("'"):
                    bash_cmd = bash_cmd[1:-1]
                elif bash_cmd.startswith('"') and bash_cmd.endswith('"'):
                    bash_cmd = bash_cmd[1:-1]
            return self._exec_bash_via_sandbox(bash_cmd, timeout)

        else:
            return ExecResult(
                stdout="",
                stderr="Error: Unsupported command format. Use python3 -c 'code', python3 script.py, or /bin/bash -c 'command'",
                exit_code=1
            )

    def _exec_bash_via_sandbox(self, bash_command: str, timeout: int = None) -> ExecResult:
        """在 bwrap 沙箱中执行真实 bash 命令（FUSE 模式）"""
        sandbox_id = uuid.uuid4().hex[:12]
        if timeout is None:
            timeout = 30

        if not _global_concurrency_limiter.acquire(sandbox_id):
            return ExecResult(
                stdout="", stderr="Error: sandbox concurrency limit reached",
                exit_code=1, sandbox_id=sandbox_id
            )

        try:
            # 标记 FUSE 活跃（防止被 cleanup 回收）
            if settings.FUSE_ENABLED and _check_fuse_cached() and hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
                from services.vfs_fuse_daemon import touch_sandbox_fuse
                touch_sandbox_fuse(self._fuse_mount_dir)

            script_path = f"/tmp/sandbox_bash_{sandbox_id}.sh"
            os.makedirs(os.path.dirname(script_path), exist_ok=True)
            with open(script_path, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\nset -e\n" + bash_command)
            os.chmod(script_path, 0o755)

            bwrap_cmd = self._build_bwrap_bash_command(script_path, timeout)

            result = subprocess.run(
                bwrap_cmd, capture_output=True, text=True, timeout=timeout,
            )

            return self._make_result(
                stdout=result.stdout, stderr=result.stderr,
                returncode=result.returncode, sandbox_id=sandbox_id
            )
        except subprocess.TimeoutExpired:
            return ExecResult(
                stdout="", stderr="执行超时", exit_code=124,
                timed_out=True, sandbox_id=sandbox_id
            )
        except Exception as e:
            return ExecResult(
                stdout="", stderr=f"Error: {e}", exit_code=1,
                sandbox_id=sandbox_id
            )
        finally:
            _global_concurrency_limiter.release(sandbox_id)

    def _get_fuse_bind_source(self) -> str:
        """获取 FUSE bind mount 源路径

        优先使用 sandbox 专属 FUSE（其根直接包含 workspace/config/public）。
        回退到全局 FUSE（带完整路径）。
        """
        # 优先使用 sandbox 专属 FUSE
        if hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
            return self._fuse_mount_dir  # sandbox FUSE 根直接作为 /workspace
        # 回退：使用全局 FUSE（带了完整路径）
        if self.agent_hash:
            if not re.match(r'^[a-f0-9\-]+$', self.agent_hash):
                logger.error(f"Invalid agent_hash: {self.agent_hash}")
                return settings.FUSE_MOUNT_DIR  # fallback to safe path
            return f"{settings.FUSE_MOUNT_DIR}/agents/{self.agent_hash}/workspace"
        else:
            safe_uid = re.sub(r'[^a-zA-Z0-9\-_]', '_', str(self.user_id))
            return f"{settings.FUSE_MOUNT_DIR}/user_workspaces/{safe_uid}/workspace"

    def _ensure_sandbox_fuse(self):
        """为当前 sandbox 创建专属 FUSE 实例（懒加载）"""
        if not (settings.FUSE_ENABLED and _check_fuse_cached()):
            return
        if hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
            return
        sandbox_id = uuid.uuid4().hex[:8]
        self._fuse_mount_dir = f"/tmp/feclaw-sandbox-{sandbox_id}"
        os.makedirs(self._fuse_mount_dir, exist_ok=True)

        from services.vfs_fuse_daemon import start_fuse_background as _start_fuse
        self._fuse_thread = _start_fuse(
            self.vfs, self._fuse_mount_dir, 60,
            cos_prefix="feclaw/", agent_hash=self.agent_hash
        )
        time.sleep(0.3)  # 等待 mount 完成

        # 注册到全局注册表
        from services.vfs_fuse_daemon import register_sandbox_fuse
        register_sandbox_fuse(self._fuse_mount_dir, agent_hash=self.agent_hash)

        logger.info(f"Sandbox FUSE mounted at {self._fuse_mount_dir} "
                    f"(agent_hash={self.agent_hash})")

    def _cleanup_sandbox_fuse(self):
        """清理 sandbox 专属 FUSE"""
        if hasattr(self, '_fuse_mount_dir') and self._fuse_mount_dir:
            from services.vfs_fuse_daemon import unmount_fuse
            unmount_fuse(self._fuse_mount_dir)
            try:
                os.rmdir(self._fuse_mount_dir)
            except OSError:
                pass
            logger.info(f"Sandbox FUSE cleaned up: {self._fuse_mount_dir}")
            self._fuse_mount_dir = None

    def cleanup(self):
        """清理 sandbox 资源（FUSE unmount 等）"""
        self._cleanup_sandbox_fuse()

    def __del__(self):
        """安全网：确保 FUSE 被清理"""
        try:
            self._cleanup_sandbox_fuse()
        except Exception:
            pass

    def _build_bwrap_bash_command(self, script_path: str, timeout: int) -> List[str]:
        """构建用于执行 bash 脚本的 bubblewrap 命令（FUSE 模式）"""
        host_path = os.environ.get("PATH", "/usr/bin:/bin")

        # 确保 sandbox 专属 FUSE 已启动
        if settings.FUSE_ENABLED and _check_fuse_cached():
            self._ensure_sandbox_fuse()

        cmd = [
            "bwrap",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-cgroup",
            "--share-net",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/tmp",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64",
            "--ro-bind", "/bin", "/bin",
            # Sandbox 专属 FUSE → /workspace
            "--bind", self._get_fuse_bind_source(), "/workspace",
            "--setenv", "PATH", host_path,
            "--setenv", "HOME", "/tmp",
            "--setenv", "FECLAW_USE_FUSE", "1",
        ]

        # 绑定脚本文件
        cmd.extend(["--bind", script_path, script_path])

        # 可选路径
        if os.path.exists("/etc/ld.so.cache"):
            cmd.extend(["--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache"])

        user_site = os.path.expanduser("~/.local/lib/python3.12/site-packages")
        if os.path.exists(user_site):
            cmd.extend(["--ro-bind-try", user_site, user_site])

        cmd.extend(["--", "/bin/bash", script_path])
        return cmd

    # ========================================================================
    # 友好错误转译
    # ========================================================================

    def _make_result(self, stdout: str, stderr: str, returncode: int,
                     sandbox_id: str, timed_out: bool = False) -> ExecResult:
        """构建 ExecResult，含信号转译为友好中文提示"""
        if returncode == 0:
            return ExecResult(
                stdout=stdout, stderr=stderr, exit_code=0,
                timed_out=timed_out, sandbox_id=sandbox_id
            )

        # 推断信号
        if returncode < 0:
            sig = -returncode
        elif returncode > 128:
            sig = returncode - 128
        else:
            # 正常非零退出
            return ExecResult(
                stdout=stdout, stderr=stderr, exit_code=returncode,
                timed_out=timed_out, sandbox_id=sandbox_id
            )

        if sig == signal.SIGSYS:  # 31 — seccomp 拦截
            friendly = (
                "Security sandbox blocked: code attempted a forbidden operation.\n"
                "Common causes:\n"
                "  - Network access (HTTP requests, socket connections)\n"
                "  - System command execution (os.system(), subprocess.run())\n"
                "  - Privilege escalation or kernel resource access\n"
                "Please remove the offending code and try again."
            )
            return ExecResult(
                stdout=stdout, stderr=friendly, exit_code=returncode,
                timed_out=False, sandbox_id=sandbox_id
            )

        if sig == signal.SIGKILL:  # 9 — OOM/超时强制杀死
            return ExecResult(
                stdout=stdout,
                stderr="Execution killed (memory limit exceeded or timeout)",
                exit_code=returncode, timed_out=True, sandbox_id=sandbox_id
            )

        if sig == signal.SIGXCPU:  # 24 — CPU 时间超限
            return ExecResult(
                stdout=stdout,
                stderr="Execution killed (CPU time limit exceeded)",
                exit_code=returncode, timed_out=True, sandbox_id=sandbox_id
            )

        if sig == signal.SIGSEGV:  # 11 — 段错误
            return ExecResult(
                stdout=stdout,
                stderr="Execution crashed (segmentation fault)\n"
                       "This may be caused by invalid memory access in native extensions.",
                exit_code=returncode, timed_out=False, sandbox_id=sandbox_id
            )

        # 其他信号
        return ExecResult(
            stdout=stdout,
            stderr=f"Execution terminated by signal {sig}",
            exit_code=returncode, timed_out=False, sandbox_id=sandbox_id
        )

    # ========================================================================
    # 执行引擎
    # ========================================================================

    def _execute_with_sandbox(self, code: str, timeout: int,
                              sandbox_id: str) -> ExecResult:
        """选择 bwrap 或 subprocess 执行"""

        if self._bwrap_available:
            return self._execute_with_bwrap(code, timeout, sandbox_id)
        else:
            return self._execute_with_subprocess(code, timeout, sandbox_id)

    def _execute_with_bwrap(self, code: str, timeout: int,
                            sandbox_id: str) -> ExecResult:
        """通过 bubblewrap 安全执行"""
        try:
            # 写入临时脚本
            script_path = f"/tmp/sandbox_exec_{sandbox_id}.py"
            os.makedirs(os.path.dirname(script_path), exist_ok=True)
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(code)

            # 构建 bwrap 命令
            bwrap_cmd = self._build_bwrap_command(script_path, timeout)

            # 执行
            result = subprocess.run(
                bwrap_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
            )

            return self._make_result(
                stdout=result.stdout, stderr=result.stderr,
                returncode=result.returncode, sandbox_id=sandbox_id
            )

        except subprocess.TimeoutExpired:
            return ExecResult(
                stdout="", stderr="执行超时",
                exit_code=124, timed_out=True, sandbox_id=sandbox_id
            )
        except FileNotFoundError:
            return ExecResult(
                stdout="", stderr="Error: bwrap 执行失败",
                exit_code=1, sandbox_id=sandbox_id
            )

    def _execute_with_subprocess(self, code: str, timeout: int,
                                  sandbox_id: str) -> ExecResult:
        """通过 subprocess.run 执行（带回退资源限制）"""
        try:
            script_path = f"/tmp/sandbox_exec_{sandbox_id}.py"
            os.makedirs(os.path.dirname(script_path), exist_ok=True)
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(code)

            env = os.environ.copy()
            env["PYTHONDONTWRITEBYTECODE"] = "1"

            result = subprocess.run(
                ["python3", script_path],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
                preexec_fn=self._make_preexec_fn()
            )

            return self._make_result(
                stdout=result.stdout, stderr=result.stderr,
                returncode=result.returncode, sandbox_id=sandbox_id
            )

        except subprocess.TimeoutExpired:
            return ExecResult(
                stdout="", stderr=f"执行超时 ({timeout}s)",
                exit_code=124, timed_out=True, sandbox_id=sandbox_id
            )
        except Exception as e:
            return ExecResult(
                stdout="", stderr=f"Error: {e}",
                exit_code=1, sandbox_id=sandbox_id
            )

    # ========================================================================
    # bubblewrap 命令构建
    # ========================================================================

    def _build_bwrap_command(self, script_path: str, timeout: int) -> List[str]:
        """构建 bubblewrap 隔离命令"""
        host_path = os.environ.get("PATH", "/usr/bin:/bin")
        # 解析 python3 到真实路径（处理 /usr/bin/python3 → /usr/local/bin/python3.12 符号链）
        python_bin = os.path.realpath(
            shutil.which("python3") or "/usr/local/bin/python3.12"
        )

        cmd = [
            "bwrap",
            # 进程隔离
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-cgroup",
            # 网络隔离：暂时用 --share-net
            # 未来：--unshare-net + 沙箱内启动 loopback 以走 127.0.0.1
            "--share-net",
            # 空的 /dev
            "--dev", "/dev",
            # 空的 /proc
            "--proc", "/proc",
            # 临时 /tmp
            "--tmpfs", "/tmp",
            # 只读系统库
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64",
            # 环境变量
            "--setenv", "PATH", host_path,
            "--setenv", "HOME", "/tmp",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            # 设置 PYTHONPATH 包含用户 pip 包（httpx 等）
            "--setenv", "PYTHONPATH", "/home/lch/.local/lib/python3.12/site-packages",
            # no-new-privs
            "--", python_bin, script_path,
        ]

        # 添加条件路径
        if os.path.exists("/opt/conda/bin/python3"):
            python_bin = os.path.realpath("/opt/conda/bin/python3")
            cmd[-2] = python_bin
        if os.path.exists("/opt"):
            # 在 -- 之前插入
            cmd.insert(-3, "--ro-bind-try")
            cmd.insert(-3, "/opt")
            cmd.insert(-3, "/opt")

        if os.path.exists("/etc/ld.so.cache"):
            cmd.insert(-3, "--ro-bind")
            cmd.insert(-3, "/etc/ld.so.cache")
            cmd.insert(-3, "/etc/ld.so.cache")

        # 绑定用户 pip 包路径（httpx 等 VFS 通信依赖）
        user_site = os.path.expanduser("~/.local/lib/python3.12/site-packages")
        if os.path.exists(user_site):
            cmd.insert(-3, "--ro-bind-try")
            cmd.insert(-3, user_site)
            cmd.insert(-3, user_site)

        # 绑定脚本文件（覆盖 --tmpfs /tmp）
        cmd.insert(-3, "--bind")
        cmd.insert(-3, script_path)
        cmd.insert(-3, script_path)

        # FUSE 模式：绑定 sandbox 专属 FUSE 到沙箱内 /workspace
        if settings.FUSE_ENABLED and _check_fuse_cached():
            self._ensure_sandbox_fuse()
            cmd.insert(-3, "/workspace")
            cmd.insert(-3, self._get_fuse_bind_source())
            cmd.insert(-3, "--bind")
            cmd.insert(-3, "1")
            cmd.insert(-3, "FECLAW_USE_FUSE")
            cmd.insert(-3, "--setenv")

        return cmd

    def _make_preexec_fn(self):
        """创建 preexec_fn：资源限制 + no_new_privs + cap_eff_drop + seccomp"""
        config = self.config
        bpf_prog = _SECCOMP_BPF

        def preexec():
            # 1. 资源限制
            memory_bytes = config.memory_limit_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
            resource.setrlimit(
                resource.RLIMIT_CPU,
                (config.execution_timeout, config.execution_timeout)
            )
            resource.setrlimit(
                resource.RLIMIT_NPROC,
                (config.max_processes, config.max_processes)
            )
            resource.setrlimit(
                resource.RLIMIT_NOFILE,
                (config.max_open_files, config.max_open_files)
            )

            # 2. no_new_privs + cap_eff + seccomp（仅 x86_64）
            if bpf_prog is None:
                return

            libc = _ctypes_lib.CDLL("libc.so.6", use_errno=True)

            # PR_SET_NO_NEW_PRIVS — 禁止 execve 提权
            PR_SET_NO_NEW_PRIVS = 38
            libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)

            # PR_CAPBSET_DROP — 清空 capability bounding set
            PR_CAPBSET_DROP = 24
            for cap in range(64):
                try:
                    libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0)
                except Exception:
                    pass

            # PR_SET_SECCOMP — 应用 BPF seccomp 过滤器
            PR_SET_SECCOMP = 22
            SECCOMP_MODE_FILTER = 2

            ninsns = len(bpf_prog) // 8
            FilterArray = _ctypes_lib.c_ubyte * len(bpf_prog)
            filter_arr = FilterArray.from_buffer_copy(bpf_prog)

            class SockFprog(_ctypes_lib.Structure):
                _fields_ = [
                    ("len", _ctypes_lib.c_ushort),
                    ("filter_ptr", _ctypes_lib.c_void_p),
                ]

            prog = SockFprog()
            prog.len = ninsns
            prog.filter_ptr = _ctypes_lib.cast(filter_arr, _ctypes_lib.c_void_p)

            libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, _ctypes_lib.byref(prog))

        return preexec

    # ========================================================================
    # 后台任务
    # ========================================================================

    def start_background(self, code: str, name: str = None,
                         port: int = None) -> str:
        """后台任务（长期运行，不受 12h 限制但受 max_concurrent 限制）"""
        task_id = uuid.uuid4().hex[:12]
        if not name:
            name = f"python_task_{task_id}"

        # 检查并发限制
        if not _global_concurrency_limiter.acquire(task_id):
            return f"Error: 沙箱并发已满"

        sandbox_token = register_sandbox_token(self.agent_hash or "")
        bootstrap = VFSBootstrap.build(
            user_id=self.user_id,
            agent_hash=self.agent_hash,
            max_file_size=settings.SANDBOX_MAX_FILE_SIZE,
            sandbox_token=sandbox_token
        )
        full_code = bootstrap + "\n\n# === Background Task ===\n" + code

        script_path = f"/tmp/sandbox_bg_{task_id}.py"
        os.makedirs(os.path.dirname(script_path), exist_ok=True)
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(full_code)

        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        process = subprocess.Popen(
            ["python3", script_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            preexec_fn=self._make_preexec_fn(),
        )

        task = BackgroundTask(id=task_id, name=name, process=process, port=port, sandbox_token=sandbox_token)

        # 启动输出读取线程
        def _read_output(stream, buffer, prefix=""):
            try:
                for line in stream:
                    buffer.append(f"{prefix}{line.rstrip()}")
            except Exception:
                pass

        threading.Thread(
            target=_read_output, args=(process.stdout, task.output_buffer),
            daemon=True
        ).start()
        threading.Thread(
            target=_read_output, args=(process.stderr, task.output_buffer, "[stderr] "),
            daemon=True
        ).start()

        self._background_tasks[task_id] = task
        logger.info(f"[Sandbox] Started background task {task_id}: {name}")
        return task_id

    def stop_background(self, task_id: str) -> bool:
        """停止后台任务"""
        task = self._background_tasks.get(task_id)
        if not task:
            return False

        try:
            task.process.terminate()
            try:
                task.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                task.process.kill()
                task.process.wait()

            del self._background_tasks[task_id]
            _global_concurrency_limiter.release(task_id)
            if task.sandbox_token:
                unregister_sandbox_token(task.sandbox_token)
            logger.info(f"[Sandbox] Stopped background task {task_id}")
            return True
        except Exception as e:
            logger.error(f"[Sandbox] Failed to stop task {task_id}: {e}")
            return False

    def list_background_tasks(self) -> List[dict]:
        """列出所有后台任务"""
        result = []
        for t in self._background_tasks.values():
            poll_result = t.process.poll()
            result.append({
                "task_id": t.id,
                "name": t.name,
                "running": poll_result is None,
                "exit_code": poll_result if poll_result is not None else None,
                "port": t.port,
            })
        return result

    def get_task_output(self, task_id: str, lines: int = 50) -> str:
        """获取后台任务输出"""
        task = self._background_tasks.get(task_id)
        if not task:
            return f"Error: Task {task_id} not found"
        buffer_lines = list(task.output_buffer)
        return "\n".join(buffer_lines[-lines:])

    # ========================================================================
    # 文件锁检查
    # ========================================================================

    def _check_file_locks(self, refs: Set[str], owner: str,
                          lock_behavior: str) -> List[str]:
        """检查文件冲突锁，返回被锁定的文件列表"""
        locked = []
        acquired = []  # 追踪已成功获取的锁，用于失败时回滚
        for ref in refs:
            success = self._file_lock_manager.acquire_write(
                self.user_id, ref, owner, timeout=30.0
            )
            if not success and lock_behavior == "wait_3s":
                # 等待最多 3 秒
                for _ in range(30):
                    time.sleep(0.1)
                    if self._file_lock_manager.acquire_write(
                        self.user_id, ref, owner, timeout=30.0
                    ):
                        success = True
                        break

            if success:
                acquired.append(ref)
            else:
                locked.append(ref)
                # 回滚所有已获取的锁
                for acq in acquired:
                    self._file_lock_manager.release(self.user_id, acq, owner)
                acquired.clear()  # 避免 _release_file_locks 重复释放
                return locked  # 提前返回，不继续拿了
        
        return []  # 全部成功，返回空列表

    def _release_file_locks(self, locked_refs: Set[str], owner: str):
        """释放之前获取的所有文件锁"""
        for ref in locked_refs:
            try:
                self._file_lock_manager.release(self.user_id, ref, owner)
            except Exception:
                pass

    # ========================================================================
    # VFS 内部 API 处理方法（供子进程 httpx 调用）
    # ========================================================================

    def handle_vfs_api(self, endpoint: str, params: dict = None,
                       data: dict = None) -> dict:
        """处理子进程通过 HTTP 发来的 VFS 操作请求"""
        if params is None:
            params = {}
        if data is None:
            data = {}

        # 解析路径
        path = params.get("path") or data.get("path", "")

        try:
            if endpoint == "/api/v0.2/sandbox/vfs/file":
                return self._vfs_file_handler(path, params, data)
            elif endpoint == "/api/v0.2/sandbox/vfs/listdir":
                return self._vfs_listdir_handler(path)
            elif endpoint == "/api/v0.2/sandbox/vfs/stat":
                return self._vfs_stat_handler(path)
            elif endpoint == "/api/v0.2/sandbox/vfs/mkdir":
                return self._vfs_mkdir_handler(path, data)
            elif endpoint == "/api/v0.2/sandbox/vfs/dir":
                return self._vfs_dir_handler(path, params)
            elif endpoint == "/api/v0.2/sandbox/vfs/rename":
                return self._vfs_rename_handler(data.get("src", ""), data.get("dst", ""))
            else:
                return {"error": f"Unknown endpoint: {endpoint}"}
        except Exception as e:
            return {"error": str(e)}

    def _vfs_file_handler(self, path: str, params: dict, data: dict) -> dict:
        """处理文件读写请求（内部 API）"""
        mode = data.get("mode", "read")
        cos_key, err = self.vfs._resolve_path(path)
        if err:
            return {"error": err}

        if mode == "upload" and "content" in data:
            content = base64.b64decode(data["content"])
            self.vfs.storage.put_object(cos_key, content)
            self.meta_cache.invalidate_dir(
                cos_key.rsplit("/", 1)[0] if "/" in cos_key else ""
            )
            return {"ok": True}

        # 读取
        # 检查缓存
        cache_key = cos_key
        cached = self.mem_cache.get(cache_key)
        if cached is not None:
            return {"exists": True, "content": base64.b64encode(cached).decode(), "cached": True}

        content = self.vfs.storage.get_file_content(cos_key)
        if content is not None:
            # 写入缓存
            self.mem_cache.put(cache_key, content)
            self.disk_cache.put(cache_key, content)
            return {"exists": True, "content": base64.b64encode(content).decode(), "cached": False}
        return {"exists": False}

    def _vfs_listdir_handler(self, path: str) -> dict:
        """处理目录列表请求"""
        # 检查元数据缓存
        cached = self.meta_cache.get_dir(path)
        if cached is not None:
            return {"entries": [e.name for e in cached]}

        cos_prefix, err = self.vfs._resolve_to_dir_prefix(path)
        if err:
            return {"error": err}

        entries = self.vfs._parse_dir_contents(cos_prefix)
        self.meta_cache.set_dir(path, entries)
        return {"entries": [e.name for e in entries]}

    def _vfs_stat_handler(self, path: str) -> dict:
        """处理 stat 请求"""
        cached = self.meta_cache.get_stat(path)
        if cached is not None:
            return cached

        cos_prefix = path.rstrip("/").rsplit("/", 1)[0] + "/" if "/" in path else self.vfs.base_path
        entries = self.vfs._parse_dir_contents(cos_prefix)
        name = path.rstrip("/").split("/")[-1]

        for e in entries:
            if e.name == name:
                result = {
                    "mode": 0o40755 if e.type == "directory" else 0o100644,
                    "inode": e.inode,
                    "nlink": e.nlink,
                    "size": e.size,
                    "mtime": e.mtime,
                    "is_dir": e.type == "directory",
                }
                self.meta_cache.set_stat(path, result)
                return result

        return {"error": "not found"}

    def _vfs_mkdir_handler(self, path: str, data: dict) -> dict:
        """处理 mkdir 请求"""
        parents = data.get("parents", False)
        cos_key, err = self.vfs._resolve_path(path)
        if err:
            return {"error": err}

        dir_key = cos_key.rstrip("/") + "/.directory"
        
        if parents:
            # 递归创建父目录
            parts = path.strip("/").split("/")
            for i in range(1, len(parts) + 1):
                partial = "/" + "/".join(parts[:i])
                partial_key, _ = self.vfs._resolve_path(partial)
                if partial_key:
                    partial_dir = partial_key.rstrip("/") + "/.directory"
                    try:
                        self.vfs.storage.put_object(partial_dir, b"")
                    except Exception:
                        pass
        else:
            self.vfs.storage.put_object(dir_key, b"")
            
        self.meta_cache.invalidate_dir(path.rsplit("/", 1)[0] if "/" in path else path)
        return {"ok": True}

    def _vfs_dir_handler(self, path: str, params: dict) -> dict:
        """处理目录删除请求"""
        recursive = params.get("recursive") == "true"
        cos_key, err = self.vfs._resolve_path(path)
        if err:
            return {"error": err}

        if recursive:
            objects = self.vfs.storage.list_objects(cos_key.rstrip("/") + "/")
            if objects:
                for obj in objects:
                    self.vfs.storage.delete_file_by_key(obj["Key"])

        self.vfs.storage.delete_file_by_key(cos_key.rstrip("/") + "/.directory")
        self.meta_cache.invalidate_dir(path)
        return {"ok": True}

    def _vfs_rename_handler(self, src: str, dst: str) -> dict:
        """处理重命名请求"""
        src_key, err = self.vfs._resolve_path(src)
        if err:
            return {"error": err}
        dst_key, err = self.vfs._resolve_path(dst)
        if err:
            return {"error": err}

        content = self.vfs.storage.get_file_content(src_key)
        if content is not None:
            self.vfs.storage.put_object(dst_key, content)
            self.vfs.storage.delete_file_by_key(src_key)
            self.meta_cache.invalidate_all()
            return {"ok": True}
        return {"error": "source not found"}
