# 安全沙箱执行环境 — 完整实现方案

> bubblewrap + seccomp + FUSE + 多层缓存
> 目标：安全隔离 + VFS 透明访问 + COS 公网延迟可接受

---

## 一、整体架构

```
主进程 (FeClaw)
│
├── FUSE 守护进程 (每个用户一个)
│   │   /tmp/vfs-mount/{user_id}/  ── 挂载点
│   │   ├── workspace/           ── 用户工作空间
│   │   ├── agent/               ── Agent 配置
│   │   └── public/              ── 公共数据（只读）
│   │
│   └── 缓存层
│       ├── MemoryCache (LRU, 64MB)
│       ├── DiskCache (/tmp/vfs-cache/{user_id}/, 512MB)
│       └── MetadataCache (目录列表, TTL=60s)
│
├── SandboxManager (改造后)
│   │
│   └── bubblewrap 子进程
│       │   
│       ├── --unshare-pid          # 独立 PID namespace
│       ├── --unshare-ipc          # 独立 IPC namespace
│       ├── --unshare-uts          # 独立 hostname
│       ├── --unshare-cgroup       # 独立 cgroup
│       ├── --dev /dev/null         # 空的 /dev
│       ├── --proc /proc           # 空的 /proc
│       ├── --tmpfs /tmp            # 临时 /tmp
│       ├── --ro-bind /usr /usr     # 只读系统库
│       ├── --ro-bind /lib /lib    
│       ├── --ro-bind-try /lib64 /lib64
│       ├── --ro-bind-try /opt/conda /opt/conda  # Python 环境
│       ├── --bind /tmp/vfs-mount/{uid} /workspace  # VFS 挂载点
│       └── --seccomp 12           # seccomp 规则文件 (fd 12)
│
└── 后台同步协程
    ├── 定时刷写脏页 (每 30s)
    ├── 延迟合并写入
    └── COS 连接池管理
```

### 关键路径

```
用户代码 open("/workspace/data.txt")
    │
    ▼ 内核 VFS
open() 发现挂载在 FUSE 上 → 发送 FUSE 请求
    │
    ▼ FUSE 守护进程 (vfs_fuse.py)
    │
    ├─ 检查 MemoryCache → 命中 → 返回数据
    │
    ├─ 未命中 → 检查 DiskCache → 命中 → 加载到内存 → 返回
    │
    └─ 未命中 → COS get_object() → 存入缓存 → 返回
```

---

## 二、FUSE 文件系统 (VFS FUSE 守护进程)

### 2.1 使用 pyfuse3

选择 `pyfuse3` 而非 `fusepy`：
- 原生 asyncio 支持，天然线程安全
- 支持 readdirplus（批量 stat，减少网络往返）
- 支持 writeback cache（内核级写缓存）
- 活跃维护

```python
# services/vfs_fuse_daemon.py

import pyfuse3
import asyncio
import stat as stat_m  # stat module alias
from typing import Dict, Optional
from dataclasses import dataclass, field

@dataclass
class CacheEntry:
    """缓存条目"""
    data: bytes
    mtime: float
    size: int
    hit_count: int = 0
    accessed_at: float = 0

class VFSFuseOperations(pyfuse3.Operations):
    """FUSE 文件系统操作层 — 映射到 COS-backed VFS"""

    def __init__(self, user_id: str, agent_hash: str = None):
        super().__init__()
        self.user_id = user_id
        
        # 后端的 VFS 实例
        from .virtual_filesystem import VirtualFileSystem
        self.vfs = VirtualFileSystem(user_id=user_id, agent_hash=agent_hash)
        
        # 缓存系统
        self.mem_cache = MemoryCache(max_size_mb=64)
        self.disk_cache = DiskCache(path=f"/tmp/vfs-cache/{user_id}/", max_size_mb=512)
        self.meta_cache = MetadataCache(ttl_seconds=60)
        
        # 脏页队列（写入缓冲区）
        self.dirty_pages: Dict[str, bytes] = {}
        self.dirty_lock = asyncio.Lock()
        
        # COS 连接池参数
        self._cos_pool_size = 16

    async def getattr(self, inode, ctx=None):
        """获取文件/目录属性"""
        # 路径 → 缓存 → COS stat
        ...
    
    async def lookup(self, parent_inode, name, ctx=None):
        """查找路径 → 返回属性"""
        ...
    
    async def readdir(self, inode, off, token):
        """列出目录 → COS list_objects"""
        ...
    
    async def open(self, inode, flags, ctx):
        """打开文件 → 返回文件句柄"""
        ...
    
    async def read(self, fh, offset, size):
        """读文件 → 缓存 → COS 懒加载"""
        ...
    
    async def write(self, fh, offset, buf):
        """写文件 → 脏页缓冲（不立即写 COS）"""
        ...
    
    async def create(self, parent_inode, name, mode, flags, ctx):
        """创建文件"""
        ...
    
    async def flush(self, fh):
        """flush → 刷脏页到 COS"""
        ...
    
    async def release(self, fh):
        """关闭文件句柄 → 刷脏页"""
        ...
    
    async def unlink(self, parent_inode, name, ctx):
        """删除文件 → COS delete_object"""
        ...
    
    async def mkdir(self, parent_inode, name, mode, ctx):
        """创建目录 → COS put_object (.directory 标记)"""
        ...
    
    async def rmdir(self, parent_inode, name, ctx):
        """删除目录 → COS 递归删除"""
        ...
    
    async def rename(self, parent_inode_old, name_old, parent_inode_new, name_new, flags, ctx):
        """重命名 → COS copy + delete"""
        ...
    
    async def statfs(self, ctx):
        """文件系统信息"""
        ...
```

### 2.2 Inode 管理

FUSE 用 inode 编号来标识文件/目录：

```python
class InodeManager:
    """INode 映射管理 — 路径 ↔ inode 双向映射"""
    
    # inode 分配策略
    ROOT_INODE = 1  # / 根目录
    _next_inode = 2
    _path_to_inode: Dict[str, int] = {}
    _inode_to_path: Dict[int, str] = {}
    
    @classmethod
    def get_inode(cls, path: str) -> int:
        if path not in cls._path_to_inode:
            cls._path_to_inode[path] = cls._next_inode
            cls._inode_to_path[cls._next_inode] = path
            cls._next_inode += 1
        return cls._path_to_inode[path]
```

### 2.3 启动/停止 FUSE 守护进程

```python
# services/sandbox_manager.py

class SandboxManager:
    
    def _mount_fuse(self):
        """挂载 FUSE 文件系统到 /tmp/vfs-mount/{user_id}/"""
        mount_point = f"/tmp/vfs-mount/{self.user_id}/"
        os.makedirs(mount_point, exist_ok=True)
        
        operations = VFSFuseOperations(self.user_id, self.agent_hash)
        
        fuse_options = pyfuse3.FUSEOptions(
            fsname=f"vfs-{self.user_id}",
            subtype="vfs-fuse",
            # 性能选项
            attr_timeout=5.0,        # 属性缓存 5 秒
            entry_timeout=5.0,       # 目录条目缓存 5 秒
            # 并发
            max_background=16,      
            foreground=False,
        )
        
        self._fuse_thread = threading.Thread(
            target=lambda: pyfuse3.main(operations, mount_point, fuse_options),
            daemon=True
        )
        self._fuse_thread.start()
        time.sleep(0.5)  # 等挂载完成
        
    def _unmount_fuse(self):
        """卸载 FUSE"""
        mount_point = f"/tmp/vfs-mount/{self.user_id}/"
        subprocess.run(["fusermount3", "-u", mount_point], check=False)
```

---

## 三、多层缓存系统

这是解决 COS 公网延迟的核心。目标：读命中 >95%，写延迟 <10ms。

### 3.1 内存缓存 (MemoryCache)

```python
@dataclass
class MemCacheEntry:
    data: bytes
    mtime: float
    size: int
    last_access: float
    access_count: int

class MemoryCache:
    """
    LRU 内存缓存
    - 最大 64MB（可配置）
    - 过期淘汰（LRU）
    - 文件过期策略：
      - < 1MB: 优先保留
      - > 10MB: 不缓存到内存（直接走磁盘缓存或 COS）
    """
    
    def __init__(self, max_size_mb: int = 64):
        self.max_bytes = max_size_mb * 1024 * 1024
        self._cache: Dict[str, MemCacheEntry] = {}
        self._current_bytes = 0
        self._lock = threading.RLock()
    
    def get(self, key: str) -> Optional[bytes]:
        """获取缓存内容（更新 LRU）"""
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            entry.last_access = time.time()
            entry.access_count += 1
            return entry.data
    
    def put(self, key: str, data: bytes, mtime: float = None):
        """写入缓存（自动淘汰）"""
        # 大文件不缓存到内存
        if len(data) > 10 * 1024 * 1024:  # > 10MB
            return
        
        with self._lock:
            # 淘汰直到有空间
            while self._current_bytes + len(data) > self.max_bytes:
                self._evict_one()
            
            entry = MemCacheEntry(
                data=data,
                mtime=mtime or time.time(),
                size=len(data),
                last_access=time.time(),
                access_count=1
            )
            
            # 如果有旧条目，先减去旧大小
            old = self._cache.get(key)
            if old:
                self._current_bytes -= old.size
            
            self._cache[key] = entry
            self._current_bytes += len(data)
    
    def _evict_one(self):
        """LRU 淘汰一个"""
        if not self._cache:
            return
        
        # 找最久没访问的
        lru_key = min(self._cache, key=lambda k: self._cache[k].last_access)
        entry = self._cache.pop(lru_key)
        self._current_bytes -= entry.size
    
    def invalidate(self, key: str):
        """失效缓存"""
        with self._lock:
            entry = self._cache.pop(key, None)
            if entry:
                self._current_bytes -= entry.size
    
    @property
    def size_mb(self) -> float:
        return self._current_bytes / (1024 * 1024)
```

### 3.2 磁盘缓存 (DiskCache)

```python
class DiskCache:
    """
    本地磁盘缓存 — 二级缓存
    - 路径: /tmp/vfs-cache/{user_id}/{sha256(path)} 
    - 最大 512MB（可配置）
    - LRU 淘汰
    - 持久化：重启后仍然可用
    """
    
    def __init__(self, path: str, max_size_mb: int = 512):
        self.root = path
        self.max_bytes = max_size_mb * 1024 * 1024
        os.makedirs(path, exist_ok=True)
        self._lock = threading.RLock()
    
    def get_path(self, key: str) -> str:
        """缓存文件路径"""
        hash_key = hashlib.sha256(key.encode()).hexdigest()
        return os.path.join(self.root, hash_key)
    
    def get(self, key: str) -> Optional[bytes]:
        """读取磁盘缓存"""
        cache_path = self.get_path(key)
        try:
            if not os.path.exists(cache_path):
                return None
            
            # 更新访问时间（用于淘汰）
            os.utime(cache_path, None)
            
            with open(cache_path, "rb") as f:
                return f.read()
        except Exception:
            return None
    
    def put(self, key: str, data: bytes):
        """写入磁盘缓存（自动淘汰）"""
        # 先检查容量
        self._ensure_space(len(data))
        
        cache_path = self.get_path(key)
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        
        with open(cache_path, "wb") as f:
            f.write(data)
    
    def _ensure_space(self, needed_bytes: int):
        """淘汰旧文件腾出空间"""
        current = self._get_total_size()
        if current + needed_bytes <= self.max_bytes:
            return
        
        # 按 atime（访问时间）排序，删除最旧的
        files = []
        for fname in os.listdir(self.root):
            fpath = os.path.join(self.root, fname)
            if os.path.isfile(fpath):
                files.append((fpath, os.path.getatime(fpath)))
        
        files.sort(key=lambda x: x[1])  # 按 atime 升序（最旧在前）
        
        for fpath, _ in files:
            if current + needed_bytes <= self.max_bytes:
                break
            size = os.path.getsize(fpath)
            os.unlink(fpath)
            current -= size
    
    def _get_total_size(self) -> int:
        total = 0
        for fname in os.listdir(self.root):
            fpath = os.path.join(self.root, fname)
            if os.path.isfile(fpath):
                total += os.path.getsize(fpath)
        return total
    
    def invalidate(self, key: str):
        """失效指定缓存"""
        cache_path = self.get_path(key)
        try:
            if os.path.exists(cache_path):
                os.unlink(cache_path)
        except Exception:
            pass
```

### 3.3 元数据缓存 (MetadataCache)

```python
class MetadataCache:
    """
    目录列表 + 文件 stat 缓存
    - COS list_objects 是很慢的操作（带网络）
    - 缓存目录内容 60 秒（可配置）
    - 写入操作后自动失效相关路径
    """
    
    def __init__(self, ttl_seconds: int = 60):
        self.ttl = ttl_seconds
        self._dir_cache: Dict[str, tuple] = {}  # path → (timestamp, entries)
        self._stat_cache: Dict[str, tuple] = {}  # path → (timestamp, stat)
        self._lock = threading.RLock()
    
    def get_dir(self, path: str) -> Optional[List]:
        with self._lock:
            entry = self._dir_cache.get(path)
            if entry is None:
                return None
            ts, data = entry
            if time.time() - ts > self.ttl:
                del self._dir_cache[path]
                return None
            return data
    
    def set_dir(self, path: str, entries: List):
        with self._lock:
            self._dir_cache[path] = (time.time(), entries)
    
    def invalidate_dir(self, prefix: str):
        """失效匹配前缀的所有目录缓存"""
        with self._lock:
            keys = [k for k in self._dir_cache if k.startswith(prefix)]
            for k in keys:
                del self._dir_cache[k]
    
    def invalidate_all(self):
        with self._lock:
            self._dir_cache.clear()
            self._stat_cache.clear()
```

### 3.4 预读策略

```python
class PrefetchEngine:
    """
    智能预读
    - 读取文件时，预测下一个可能需要的文件
    - 读取目录时，预取前 N 个文件的内容
    - 基于访问模式的学习
    """
    
    def __init__(self, mem_cache: MemoryCache, storage):
        self.mem_cache = mem_cache
        self.storage = storage
        self._pattern_cache: Dict[str, List[str]] = {}
    
    async def on_read(self, path: str):
        """读取后的预读预测"""
        # 预测策略：
        # 1. 同目录下的其他文件（批处理场景）
        # 2. 顺序相邻文件（日志读取场景）
        # 3. 学习过的访问模式
        
        dir_path = os.path.dirname(path)
        filename = os.path.basename(path)
        
        # 策略1：同目录相邻文件（如 data_01.json, data_02.json...）
        base_name = re.sub(r'\d+', '', os.path.splitext(filename)[0])
        ext = os.path.splitext(filename)[1]
        
        # 异步预取相邻文件
        asyncio.create_task(self._prefetch_sibling(dir_path, base_name, ext))
```

### 3.5 写入缓冲 / 延迟刷写

```python
class WriteBuffer:
    """
    写入缓冲区（脏页管理）
    - 写入不立即写 COS（延迟 30 秒合并）
    - 短时间内对同一文件的多次写入合并为一次 COS 请求
    - 定时器：每 30 秒批量刷脏页
    - 强制 flush：文件关闭时立即刷
    """
    
    def __init__(self, storage, meta_cache, flush_interval=30):
        self.storage = storage
        self.meta_cache = meta_cache
        self._dirty: Dict[str, bytes] = {}
        self._lock = asyncio.Lock()
        self._flush_task: Optional[asyncio.Task] = None
    
    async def write(self, cos_key: str, data: bytes):
        """写入缓冲区（不立即刷）"""
        async with self._lock:
            self._dirty[cos_key] = data
            # 失效元数据缓存
            self.meta_cache.invalidate_dir(cos_key.rsplit("/", 1)[0])
    
    async def flush(self, cos_key: str = None):
        """刷脏页到 COS"""
        async with self._lock:
            if cos_key:
                keys = [cos_key]
            else:
                keys = list(self._dirty.keys())
        
        # 批量并发上传
        tasks = []
        for key in keys:
            data = self._dirty.pop(key, None)
            if data:
                tasks.append(self._upload_one(key, data))
        
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    
    async def _upload_one(self, key: str, data: bytes):
        """上传单个文件到 COS"""
        try:
            await asyncio.to_thread(self.storage.put_object, key, data)
        except Exception as e:
            logger.error(f"[WriteBuffer] 上传失败 {key}: {e}")
            # 写失败放回队列（下次再试）
            async with self._lock:
                self._dirty.setdefault(key, data)
    
    async def _periodic_flush(self):
        """定时刷写（每 30 秒）"""
        while True:
            await asyncio.sleep(30)
            async with self._lock:
                if self._dirty:
                    logger.info(f"[WriteBuffer] 定时刷写 {len(self._dirty)} 个脏页")
            await self.flush()
```

---

## 四、bubblewrap 沙箱子进程

### 4.1 安装

```bash
sudo apt install bubblewrap
# WSL2 上需要确认 user namespace 已启用
```

### 4.2 改造 SandboxManager

```python
class SandboxManager:
    
    def __init__(self, vfs, user_id: str):
        self.vfs = vfs
        self.user_id = str(user_id)
        self.agent_hash = vfs.agent_id
        self.config = SandboxConfig()
        
        # FUSE 挂载点
        self._fuse_mount = f"/tmp/vfs-mount/{user_id}"
        
        # 缓存 + 写缓冲
        self.mem_cache = MemoryCache(max_size_mb=64)
        self.disk_cache = DiskCache(path=f"/tmp/vfs-cache/{user_id}/", max_size_mb=512)
        self.meta_cache = MetadataCache(ttl_seconds=60)
        self.write_buffer = WriteBuffer(self.vfs.storage, self.meta_cache)
        
        # COS 连接池（多路复用 HTTP 连接）
        self._cos_session = self._init_cos_session()
    
    def _init_cos_session(self):
        """初始化 COS 连接池"""
        import httpx
        return httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=16,         # 最大连接数
                max_keepalive_connections=8, # 保持活跃的连接
                keepalive_expiry=30,        # keep-alive 30 秒
            ),
            timeout=30.0
        )
    
    def exec_code(self, code: str, timeout: int = None) -> ExecResult:
        """（改造后）通过 bubblewrap 安全执行代码"""
        
        if not shutil.which("bwrap"):
            return ExecResult(
                stdout="",
                stderr="Error: bubblewrap 未安装。运行: sudo apt install bubblewrap",
                exit_code=1
            )
        
        # 1. 确保 FUSE 已挂载
        self._ensure_fuse_mounted()
        
        # 2. 生成 seccomp 策略文件
        seccomp_file = self._generate_seccomp_policy()
        
        # 3. 构建 bubblewrap 命令
        bwrap_cmd = self._build_bwrap_command(seccomp_file, code, timeout)
        
        # 4. 执行
        try:
            result = subprocess.run(
                bwrap_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return ExecResult(
                stdout=result.stdout,
                stderr=result.stderr,
                exit_code=result.returncode
            )
        except subprocess.TimeoutExpired:
            return ExecResult(
                stdout="", stderr="执行超时",
                exit_code=124, timed_out=True
            )
    
    def _build_bwrap_command(self, seccomp_file: str, code: str, timeout: int) -> List[str]:
        """构建 bubblewrap 隔离命令"""
        
        # 获取当前 shell 的 PATH，传给沙箱
        host_path = os.environ.get("PATH", "/usr/bin:/bin")
        
        # 生成 python3 可执行路径
        python_bin = shutil.which("python3") or "/usr/bin/python3"
        
        # 构建 bwrap 参数
        cmd = [
            "bwrap",
            # 进程隔离
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-cgroup",
            
            # 网络隔离（不连外网）
            "--unshare-net",
            
            # 空的 /dev（只提供 /dev/null, /dev/zero, /dev/random）
            "--dev", "/dev",
            "--dev-bind", "/dev/null", "/dev/null",
            "--dev-bind", "/dev/zero", "/dev/zero",
            "--dev-bind-try", "/dev/random", "/dev/random",
            "--dev-bind-try", "/dev/urandom", "/dev/urandom",
            
            # 空的 /proc（只读）
            "--proc", "/proc",
            
            # 临时 /tmp（进程独享）
            "--tmpfs", "/tmp",
            
            # 只读系统库
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64",
            "--ro-bind-try", "/opt", "/opt",
            "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache" if os.path.exists("/etc/ld.so.cache") else "--tmpfs", "/tmp",
            
            # 环境变量
            "--setenv", "PATH", host_path,
            "--setenv", "HOME", "/tmp",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            
            # 工作目录
            "--chdir", "/workspace",
            
            # 挂载 VFS 到 /workspace
            "--bind", self._fuse_mount, "/workspace",
            
            # 只读 /etc 部分（DNS、passwd 等）
            "--ro-bind-try", "/etc/passwd", "/etc/passwd",
            "--ro-bind-try", "/etc/group", "/etc/group",
            
            # seccomp 策略
            "--seccomp", "10",  # 文件描述符 10
        ]
        
        # 处理条件路径（WSL2 可能需要特殊路径）
        if os.path.exists("/opt/conda/bin/python3"):
            python_bin = "/opt/conda/bin/python3"
        
        # 最后：执行命令
        cmd += [
            "--",
            python_bin, "-c", code
        ]
        
        return cmd
    
    def _generate_seccomp_policy(self) -> str:
        """
        生成 BPF seccomp 策略
        白名单模式，只允许安全的 syscall
        """
        policy = """
# 白名单策略：只允许 Python 运行必需的系统调用
# 格式: [syscall]: [action]

# 文件操作（必须走 FUSE，但 FUSE 本身需要这些 syscall）
read: allow
write: allow
open: allow
openat: allow
close: allow
stat: allow
lstat: allow
fstat: allow
newfstatat: allow
pread64: allow
pwrite64: allow
readv: allow
writev: allow

# 内存管理
mmap: allow
munmap: allow
mprotect: allow
brk: allow
mremap: allow

# 进程管理
clone: allow  # 但限制参数
clone3: allow
exit: allow
exit_group: allow
wait4: allow
getpid: allow
gettid: allow

# 网络（禁止——无网络沙箱）
socket: errno 38
connect: errno 38
accept: errno 38
listen: errno 38
bind: errno 38

# 危险操作
execve: errno 1
execveat: errno 1
fork: errno 1
vfork: errno 1
ptrace: errno 1
personality: errno 1
reboot: errno 1
mount: errno 1
umount: errno 1
umount2: errno 1
swapon: errno 1
swapoff: errno 1
sethostname: errno 1
setdomainname: errno 1
init_module: errno 1
delete_module: errno 1
kexec_load: errno 1
bpf: errno 1
perf_event_open: errno 1
keyctl: errno 1

# 默认：拒绝
default: errno 1
"""
        # 写入临时文件
        policy_path = f"/tmp/seccomp-{self.user_id}.bpf"
        with open(policy_path, "w") as f:
            f.write(policy)
        return policy_path
```

### 4.3 FUSE 挂载生命周期管理

```python
class SandboxManager:
    
    _fuse_instances: Dict[str, 'SandboxManager'] = {}  # 全局共享
    
    def _ensure_fuse_mounted(self):
        """确保 FUSE 守护进程已在运行"""
        mount_point = self._fuse_mount
        
        # 检查是否已挂载
        if os.path.ismount(mount_point):
            # 检查对应进程是否存在
            try:
                result = subprocess.run(
                    ["stat", "-f", mount_point],
                    capture_output=True, text=True, timeout=2
                )
                if "vfs-fuse" in result.stdout:
                    return  # 已挂载且健康
            except:
                pass
        
        # 启动 FUSE 守护进程
        self._start_fuse_daemon()
    
    def _start_fuse_daemon(self):
        """启动 FUSE 守护进程"""
        import multiprocessing
        
        mount_point = self._fuse_mount
        os.makedirs(mount_point, exist_ok=True)
        
        def _run_fuse(user_id, agent_hash, mount_point):
            """在独立进程中运行 FUSE（不阻塞主线程）"""
            import pyfuse3
            ops = VFSFuseOperations(user_id, agent_hash)
            pyfuse3.main(ops, mount_point)
        
        # 使用 multiprocessing 启动守护进程
        self._fuse_process = multiprocessing.Process(
            target=_run_fuse,
            args=(self.user_id, self.agent_hash, mount_point),
            daemon=True
        )
        self._fuse_process.start()
        
        # 等待挂载完成
        for _ in range(50):  # 最多等 5 秒
            time.sleep(0.1)
            if os.path.ismount(mount_point):
                logger.info(f"[Sandbox] FUSE 已挂载到 {mount_point}")
                return
        logger.warning(f"[Sandbox] FUSE 挂载超时")
```

---

## 五、性能分析

### 5.1 延迟预算

| 操作 | 无缓存 | 内存缓存命中 | 磁盘缓存命中 | 备注 |
|------|:-----:|:----------:|:----------:|------|
| `open()` 小文件 (1KB) | 50-150ms | **<1ms** | 5-15ms | writeback 模式更快 |
| `open()` 大文件 (1MB) | 80-200ms | **<2ms** | 8-20ms | 磁盘缓存读 1MB ≈ 5-15ms |
| `readdir()` 100个文件 | 80-200ms | **<0.5ms** | — | 元数据缓存 TTL=60s |
| `write()` 小文件 | **<1ms** | <1ms | — | 写缓冲区，异步刷 COS |
| `write()` 大文件 | **<2ms** | — | — | 本地缓冲，30s 后合并上传 |
| `stat()` | 50-150ms | **<0.1ms** | — | 元数据缓存 |

### 5.2 缓存命中率预期

| 场景 | 预期内存命中率 | 预期磁盘命中率 | 
|------|:------------:|:------------:|
| 启动后首次（读配置文件） | ~0% | ~0% |
| 单次沙箱执行 | 20-40% | 10-20% |
| **高频任务（重复执行）** | **80-95%** | **95-99%** |
| 批量文件处理 | 60-80% | 70-90% |

### 5.3 网络延迟优化

```python
class OptimizedCOSClient:
    """
    COS 客户端优化层
    
    关键优化：
    1. HTTP/2 多路复用（减少 SSL 握手）
    2. 连接池（复用 TCP 连接）
    3. 批量请求（合并多个小请求）
    4. 区域选择（腾讯云 COS 在国内有节点）
    5. 压缩传输（小文件自动压缩）
    """
    
    def __init__(self):
        self._pool = httpx.AsyncClient(
            # HTTP/2 支持（减少延迟）
            http2=True,
            limits=httpx.Limits(
                max_connections=32,
                max_keepalive_connections=16,
                keepalive_expiry=60,
            ),
            # 超时设置
            timeout=httpx.Timeout(
                connect=5.0,     # 连接超时 5s
                read=30.0,       # 读超时 30s
                write=30.0,      # 写超时 30s
                pool=5.0,        # 等连接池超时 5s
            )
        )
        # DNS 缓存（减少 DNS 查询）
        self._dns_cache = {}
    
    async def get_file(self, cos_key: str) -> bytes:
        """取文件内容（带压缩）"""
        url = f"https://{BUCKET}.cos.{REGION}.myqcloud.com/{cos_key}"
        
        # 优先用 Accept-Encoding 压缩
        response = await self._pool.get(
            url,
            headers={"Accept-Encoding": "gzip, deflate"},
            auth=(settings.TENCENT_COS_SECRET_ID, settings.TENCENT_COS_SECRET_KEY)
        )
        return response.content
```

---

## 六、启动脚本与安装

### 6.1 安装依赖

```bash
# 1. bubblewrap
sudo apt install bubblewrap

# 2. FUSE (libfuse3)
sudo apt install libfuse3-dev fuse3

# 3. Python FUSE 绑定
pip install pyfuse3

# 4. WSL2 额外配置（如果需要）
echo "kernel.unprivileged_userns_clone=1" | sudo tee /etc/sysctl.d/00-userns.conf
sudo sysctl --system
```

### 6.2 初始化脚本

```python
# scripts/init_sandbox.py
"""沙箱初始化脚本：检查依赖 + 安装 + 测试"""

def check_environment():
    """检查环境"""
    checks = {
        "bwrap": shutil.which("bwrap"),
        "fusermount3": shutil.which("fusermount3"),
        "libfuse3": os.path.exists("/usr/lib/x86_64-linux-gnu/libfuse3.so"),
        "pyfuse3": _check_package("pyfuse3"),
        "user_namespace": _check_user_namespace(),
    }
    
    missing = [k for k, v in checks.items() if not v]
    if missing:
        print(f"❌ 缺少依赖: {', '.join(missing)}")
        return False
    
    print("✅ 环境检查通过")
    return True
```

---

## 七、迁移计划

### Phase 1 — 性能基线（之前评估报告的 Phase 1 替换为此）

**目标**：停止将 COS 文件同步到本地文件系统。而是走 VFS 操作。

改动最小：SandboxManager.exec_code() 中注入 VFS-compat 模块到子进程。

```python
# 注入代码放在用户代码之前
VFS_BOOTSTRAP = r"""
import sys, os, builtins

# 在子进程中连接到宿主的 VFS
# 通过 stdin 或环境变量传递 VFS 连接信息
# 使用 httpx 通过 FeClaw API 代理文件操作

_real_open = builtins.open
_vfs_enabled = True

def _vfs_open(path, mode='r', *args, **kwargs):
    if _vfs_enabled and path.startswith('/workspace/'):
        # 通过 HTTP API 走 VFS
        ...
    return _real_open(path, mode, *args, **kwargs)

builtins.open = _vfs_open
"""
```

**时间**：2-3 天

### Phase 2 — FUSE 挂载

**目标**：用 FUSE 守护进程替换 monkey-patch

- 实现 `VFSFuseOperations` 完整回调
- 缓存层（MemoryCache + DiskCache + MetadataCache + WriteBuffer）
- 每个用户独立 FUSE 进程
- 沙箱子进程直接 `--bind` FUSE 挂载点

**时间**：1 周

### Phase 3 — bubblewrap + seccomp

**目标**：加上真正的进程隔离

- 安装 bubblewrap
- seccomp 白名单策略
- WSL2 兼容性测试
- 后台任务支持（`start_background` 改造）

**时间**：3-5 天（与 Phase 2 可并行）

---

## 八、边界情况 & 注意点

### WSL2 已知限制

| 功能 | WSL2 支持 | 替代方案 |
|------|:--------:|---------|
| User namespace | ✅ 需开启 | kernel.unprivileged_userns_clone=1 |
| Network namespace | ⚠️ 部分 | 可能无法完全隔离网络 |
| FUSE | ✅ | 可能需要挂载 fuse 内核模块 |
| seccomp | ✅ | 支持完整 |
| cgroup v2 | ✅ | WSL2 默认 cgroup v2 |

### 安全边界

```
┌─────────────────────────────────────────┐
│  bubblewrap 沙箱                         │
│  ├── 看不到宿主机进程 (PID namespace)     │
│  ├── 看不到宿主机文件系统 (mount ns)      │
│  ├── 连不了网 (net namespace + seccomp)  │
│  ├── 无法 fork/execve                    │
│  ├── 无法使用 ptrace                     │
│  └── 无法加载内核模块                     │
├─────────────────────────────────────────┤
│  FUSE 挂载点                             │
│  ├── /workspace/ 可读写                  │
│  └── /workspace/agent/ 只读              │
├─────────────────────────────────────────┤
│  Seccomp 墙                              │
│  ├── 拒绝 socket/connect（无网络）       │
│  ├── 拒绝 execve（不能跑子进程）         │
│  ├── 拒绝 ptrace/bpf/perf（不能调试）    │
│  └── 白名单只允许安全 syscall            │
└─────────────────────────────────────────┘
```

### 线程安全总结

| 组件 | 并发模型 | 锁策略 |
|------|---------|--------|
| FUSE 守护进程 | asyncio 单线程 | asyncio.Lock + 细粒度协程锁 |
| MemoryCache | 多线程安全 | threading.RLock |
| DiskCache | 多线程安全 | threading.RLock |
| MetadataCache | 多线程安全 | threading.RLock |
| WriteBuffer | asyncio 安全 | asyncio.Lock |
| COS 客户端 | 连接池复用 | httpx.AsyncClient 线程安全 |
| 多个用户 | 完全隔离 | 各自独立实例，不共享状态 |

---

## 九、智能预取（代码解析 + 预热缓存）

收到代码执行请求时，**在启动 sandbox 之前**先解析代码，把涉及的文件预拉取到缓存。

### 9.1 AST 静态分析提取文件路径

```python
import ast
from typing import Set

class CodeFileAnalyzer:
    """
    静态分析 Python 代码，提取所有文件路径引用
    使用 AST 解析（安全，不执行代码）
    """
    
    # 常见的文件操作函数/方法
    _FILE_OPS = {
        'open', 'read_text', 'write_text', 'read_bytes', 'write_bytes',
        'iterdir', 'glob', 'rglob', 'stat', 'unlink', 'rename',
        'copy', 'move', 'exists', 'isfile', 'isdir',
    }
    
    @classmethod
    def extract_file_refs(cls, code: str) -> Set[str]:
        """
        从代码中提取所有可能引用的文件路径
        
        返回相对于 /workspace 的路径列表
        """
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return set()  # 代码有语法错误，没法分析
        
        refs = set()
        
        for node in ast.walk(tree):
            # 1. open("data.json") 或 open(f"data_{i}.json")
            if isinstance(node, ast.Call):
                func = cls._get_call_name(node)
                if func in ('open',):
                    if node.args:
                        path = cls._try_extract_string(node.args[0])
                        if path:
                            refs.add(path)
                
                # 2. pathlib: Path("data.json").read_text()
                if func in cls._FILE_OPS and isinstance(node.func, ast.Attribute):
                    if isinstance(node.func.value, ast.Call):
                        if cls._get_call_name(node.func.value) == 'Path':
                            if node.func.value.args:
                                path = cls._try_extract_string(node.func.value.args[0])
                                if path:
                                    refs.add(path)
            
            # 3. os.path.join("dir", "file.json") — 部分信息
            # 4. f-string 动态路径 — 只能做模式推断
            
            # 5. with open(...) as f: 模式 (同上，ast.Call 已覆盖)
        
        return refs
    
    @classmethod
    def _get_call_name(cls, node: ast.Call) -> str:
        """获取函数名，如 open, Path, json.load"""
        if isinstance(node.func, ast.Name):
            return node.func.id
        elif isinstance(node.func, ast.Attribute):
            return node.func.attr
        return ""
    
    @classmethod
    def _try_extract_string(cls, node) -> Optional[str]:
        """尝试从 AST 节点提取字符串值"""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return None  # 变量，无法静态确定
        return None
```

### 9.2 预取执行流程

```
收到代码执行请求
    │
    ├── CodeFileAnalyzer.extract_file_refs(code)
    │   └── 返回 {"data.json", "config/settings.yaml", "output/report.md"}
    │
    ├── 对这些路径启动并行预取
    │   ├── data.json → cos.get_object → 写入 MemoryCache + DiskCache
    │   ├── config/settings.yaml → cos.get_object → 写入缓存
    │   ├── output/ → cos.list_objects → 写入 MetaCache
    │   └── 不存在的文件 → 跳过（不会报错）
    │
    ├── 预取完成 → 启动 bubblewrap 子进程
    │
    └── 子进程 open("data.json") → 内存缓存命中 → 0.5ms 返回
```

### 9.3 模糊匹配

对于无法静态确定的路径（f-string、变量拼接）：

```python
class CodeFileAnalyzer:
    @classmethod
    def extract_patterns(cls, code: str) -> Set[str]:
        """
        提取路径模式（用于通配符预取）
        
        例: data_{i}.json → data_ 开头的 .json 文件全预取
        """
        patterns = set()
        tree = ast.parse(code)
        
        for node in ast.walk(tree):
            # f-string 中的路径
            if isinstance(node, ast.JoinedStr):
                # 提取常量部分作为前缀
                parts = []
                for value in node.values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        parts.append(value.value)
                if parts:
                    prefix = "".join(parts)
                    patterns.add(prefix)
        
        return patterns
```

### 9.4 预取配置

```python
class PrefetchConfig:
    """预取策略配置"""
    
    # 最大预取文件数（避免预取太多拖慢启动）
    MAX_PREFETCH_FILES = 20
    
    # 预取文件最大总大小（50MB，防止一次预取拉太多）
    MAX_PREFETCH_TOTAL_BYTES = 50 * 1024 * 1024
    
    # 超时：预取等待最长时间
    PREFETCH_TIMEOUT = 5.0  # 5 秒，超过就不等了直接启动
```

---

## 十、大小上限 + 速度限流

### 10.1 文件大小限制

```python
class VFSFuseOperations:
    
    # 单文件大小上限
    MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB
    
    async def read(self, fh, offset, size):
        """读文件（带大小检查）"""
        fi = self._file_handles.get(fh)
        if not fi:
            raise pyfuse3.FUSEError(errno.EBADF)
        
        # 文件大小检查
        if fi.size > self.MAX_FILE_SIZE:
            logger.warning(f"[Sandbox] 拒绝读取超大文件: {fi.path} ({fi.size} bytes)")
            raise pyfuse3.FUSEError(errno.EFBIG)  # File too large
        
        # 速率限制
        await self._rate_limiter.consume(size)
        
        # ... 正常读缓存/COS ...
    
    async def write(self, fh, offset, buf):
        """写文件（拒绝写入会导致文件超过限制）"""
        fi = self._file_handles.get(fh)
        
        # 检查写入后文件大小
        new_size = max(fi.size, offset + len(buf))
        if new_size > self.MAX_FILE_SIZE:
            logger.warning(f"[Sandbox] 拒绝写入超大文件: {fi.path} (结果大小 {new_size})")
            raise pyfuse3.FUSEError(errno.EFBIG)
        
        # 速率限制
        await self._rate_limiter.consume(len(buf))
        
        # ...
```

### 10.2 令牌桶速率限制器

```python
import time
import asyncio

class TokenBucket:
    """
    令牌桶算法 — 限制文件读写速率
    每个用户/每个沙箱实例独立
    
    Example:
        限制 1MB/s 上行:
        bucket = TokenBucket(rate=1_000_000, burst=2_000_000)
    """
    
    def __init__(self, rate: float, burst: float = None):
        """
        Args:
            rate: 令牌填充速率（字节/秒）
            burst: 最大突发量（字节），默认 = rate * 2
        """
        self.rate = rate
        self.burst = burst or rate * 2
        self.tokens = self.burst
        self.last_refill = time.monotonic()
        self._lock = asyncio.Lock()
    
    async def consume(self, tokens: int) -> bool:
        """
        消费 tokens 个令牌
        
        Returns:
            True: 允许操作
            False: 超速（会阻塞直到可用）
        """
        while True:
            async with self._lock:
                self._refill()
                if self.tokens >= tokens:
                    self.tokens -= tokens
                    return True
            
            # 令牌不够，等一会再试
            wait = (tokens - self.tokens) / self.rate if self.tokens < tokens else 0
            await asyncio.sleep(min(wait, 0.1))
    
    def _refill(self):
        now = time.monotonic()
        elapsed = now - self.last_refill
        self.tokens = min(self.burst, self.tokens + elapsed * self.rate)
        self.last_refill = now
```

### 10.3 限流配置

```python
class RateLimitConfig:
    """
    沙箱限流配置
    每个用户独立，不跨用户共享
    """
    
    # 读速度限制（下行：从 COS 读到内存）
    READ_RATE = 1 * 1024 * 1024    # 1 MB/s
    READ_BURST = 5 * 1024 * 1024   # 突发：5 MB（允许短时间突增）
    
    # 写速度限制（上行：从内存写到 COS）
    WRITE_RATE = 1 * 1024 * 1024   # 1 MB/s
    WRITE_BURST = 2 * 1024 * 1024  # 突发：2 MB
    
    # 文件大小限制
    MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB
    
    # COS API 调用频率限制
    COS_API_RATE = 100   # 每秒最多 100 次 COS API 调用
    COS_API_BURST = 200
```

---

## 十一、并发文件访问锁（跨会话/跨渠道）

### 11.1 问题分析

用户从微信和网页**同时**发送代码执行请求：

```
微信: sandbox_A 写入 /workspace/data.json
网页: sandbox_B 读取 /workspace/data.json  
         → 读到脏数据（写了一半或版本不一致）
或者
微信: sandbox_A 写入 /workspace/data.json
网页: sandbox_B 也在写入 /workspace/data.json
         → 后刷写的覆盖前一个的结果（lost update）
```

### 11.2 文件级分布式锁

```python
import time
import threading
import hashlib
from typing import Optional

class FileLock:
    """
    文件级读写锁
    
    特性：
    - 按 user_id + file_path 加锁
    - 读锁共享（多个读不互斥）
    - 写锁排他（读和写、写和写互斥）
    - 自动超时（30 秒后释放，防止死锁）
    - 跨进程/跨渠道生效（数据库持久化）
    
    锁类型：
    - SHARED: 读锁（多个读可以同时）
    - EXCLUSIVE: 写锁（独占地写）
    """
    
    LOCK = "R"  # 读锁
    LOCK = "W"  # 写锁

class DistributedFileLock:
    """
    分布式文件锁管理器
    
    使用 SQLite 作为锁存储（简单、可靠、跨进程）
    - 所有 FeClaw 进程共享同一个锁数据库
    - 同一用户的所有沙箱实例都受约束
    """
    
    def __init__(self, db_path: str = "/tmp/feclaw_file_locks.db"):
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("""
            CREATE TABLE IF NOT EXISTS file_locks (
                user_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                lock_type TEXT NOT NULL,  -- 'R' or 'W'
                owner TEXT NOT NULL,       -- 锁持有者（沙箱ID）
                acquired_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                PRIMARY KEY (user_id, file_path, owner)
            )
        """)
        self._conn.commit()
        
        # 清理过期锁的线程
        self._cleaner_thread = threading.Thread(target=self._cleanup_loop, daemon=True)
        self._cleaner_thread.start()
    
    def acquire_read(self, user_id: str, file_path: str, 
                     owner: str, timeout: float = 30.0) -> bool:
        """
        获取读锁
        
        条件：
        - 没有其他写锁（可以同时有多个读锁）
        """
        # 清理过期锁
        self._cleanup_expired()
        
        now = time.time()
        expires = now + timeout
        
        # 检查是否有活跃的写锁
        cursor = self._conn.execute("""
            SELECT COUNT(*) FROM file_locks
            WHERE user_id = ? AND file_path = ? 
              AND lock_type = 'W' AND expires_at > ?
        """, (user_id, file_path, now))
        
        if cursor.fetchone()[0] > 0:
            return False  # 有写锁，不能读
        
        # 获取读锁
        self._conn.execute("""
            INSERT OR REPLACE INTO file_locks
            (user_id, file_path, lock_type, owner, acquired_at, expires_at)
            VALUES (?, ?, 'R', ?, ?, ?)
        """, (user_id, file_path, owner, now, expires))
        self._conn.commit()
        return True
    
    def acquire_write(self, user_id: str, file_path: str,
                      owner: str, timeout: float = 30.0) -> bool:
        """
        获取写锁（排他）
        
        条件：
        - 没有其他任何锁（读或写）
        """
        self._cleanup_expired()
        
        now = time.time()
        expires = now + timeout
        
        # 检查是否有任何活跃的锁
        cursor = self._conn.execute("""
            SELECT COUNT(*) FROM file_locks
            WHERE user_id = ? AND file_path = ?
              AND owner != ? AND expires_at > ?
        """, (user_id, file_path, owner, now))
        
        if cursor.fetchone()[0] > 0:
            return False  # 有其他锁，不能写
        
        # 获取写锁
        self._conn.execute("""
            INSERT OR REPLACE INTO file_locks
            (user_id, file_path, lock_type, owner, acquired_at, expires_at)
            VALUES (?, ?, 'W', ?, ?, ?)
        """, (user_id, file_path, owner, now, expires))
        self._conn.commit()
        return True
    
    def release(self, user_id: str, file_path: str, owner: str):
        """释放锁"""
        self._conn.execute("""
            DELETE FROM file_locks
            WHERE user_id = ? AND file_path = ? AND owner = ?
        """, (user_id, file_path, owner))
        self._conn.commit()
    
    def _cleanup_expired(self):
        """清理过期锁"""
        now = time.time()
        self._conn.execute("""
            DELETE FROM file_locks WHERE expires_at < ?
        """, (now,))
        self._conn.commit()
    
    def _cleanup_loop(self):
        """定期清理（每 10 秒）"""
        while True:
            time.sleep(10)
            try:
                self._cleanup_expired()
            except Exception:
                pass
```

### 11.3 FUSE 层的锁集成

```python
class VFSFuseOperations:
    
    # 全局锁管理器（所有 FUSE 实例共享）
    _lock_manager = DistributedFileLock()
    
    async def open(self, inode, flags, ctx):
        """打开文件（尝试获取对应锁）"""
        path = self._inode_to_path(inode)
        user_id = self.user_id
        owner = f"fuse-{user_id}-{id(self)}"
        
        # 判断是读还是写操作
        is_write = bool(flags & (os.O_WRONLY | os.O_RDWR))
        
        if is_write:
            acquired = self._lock_manager.acquire_write(user_id, path, owner)
            if not acquired:
                raise pyfuse3.FUSEError(errno.EAGAIN)  # 资源暂时不可用
        else:
            # 读锁非必须（读不损坏数据），但加读锁可以保证一致性
            self._lock_manager.acquire_read(user_id, path, owner)
        
        # ...
```

### 11.4 执行队列（可选增强）

对于需要等待锁的情况，可以改为队列执行，而不是直接拒绝：

```python
class SandboxExecutionQueue:
    """
    沙箱执行队列
    如果有冲突锁，排队等待而不是直接返回错误
    """
    
    def __init__(self, user_id: str):
        self.user_id = user_id
        self._queue = asyncio.Queue()
        self._lock = asyncio.Lock()
    
    async def execute(self, code: str, timeout: int) -> ExecResult:
        """
        排队执行代码
        
        如果与其他 sandbox 有文件冲突，自动排队
        """
        # 分析代码涉及的文件
        refs = CodeFileAnalyzer.extract_file_refs(code)
        
        # 预取
        prefetcher = PrefetchEngine(self.mem_cache, self.storage)
        await prefetcher.prefetch_files(refs)
        
        # 检查文件锁
        with self._lock:
            for ref in refs:
                if not self._lock_manager.acquire_write(self.user_id, ref, ...):
                    # 有冲突，需要排队
                    return await self._queue_execute(code, refs)
        
        # 无冲突，直接执行
        return await self._do_execute(code)
```

---

## 十二、总结

```
                    ┌──────────────┐
                    │  FeClaw App  │
                    └──────┬───────┘
                           │
              ┌────────────┴────────────┐
              │                         │
        ┌─────▼─────┐           ┌──────▼──────┐
        │  FUSE 守护  │           │  COS 缓存层  │
        │ (每个用户)  │◄─────────►│  Mem+Disk   │
        └─────┬─────┘           └──────┬──────┘
              │                        │
              │                   ┌────▼────┐
              │                   │   COS   │
              │                   │ (Tencent)│
              │                   └─────────┘
        ┌─────▼─────┐
        │ bubblewrap │
        │  子进程    │
        │            │
        │ /workspace │  ← FUSE 挂载点
        │  走缓存    │  ← 写入异步刷 COS
        │ seccomp墙  │  ← execve/socket 全拦
        └────────────┘
```

期望效果：
- **安全**：bubblewrap + seccomp 双层隔离，无网络，无 fork
- **快**：内存缓存 <1ms、磁盘缓存 5-15ms、写入 <1ms（异步刷 COS）
- **透明**：`open()` 就跟操作本地文件一样
- **解耦**：完全脱离 OpenClaw，可独立部署
