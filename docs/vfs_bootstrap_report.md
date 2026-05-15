# VFS Bootstrap 注入层现状报告

> 在子进程代码执行前注入的 Monkey Patch 层，将文件操作透明代理到 VFS

---

## 整体架构

```
子进程启动
    │
bwrap --bind /tmp/feclaw-sandbox.sock /tmp/vfs.sock
    │
python3 -c "
    [VFS Bootstrap 代码]  ← 先注入
    [seccomp 设置代码]     ← 再应用 BPF 过滤器
    [用户代码]             ← 最后执行用户代码
"
```

## Hook 覆盖清单

### builtins

| 原始函数 | 替换后行为 | 备注 |
|---------|-----------|------|
| `open()` | `_vfs_open()` → 判断路径，走 VFS 或真实 FS | 支持 r/w/a/rb/wb/r+/w+ 所有模式 |

### os 模块

| 原始函数 | 替换后行为 |
|---------|-----------|
| `os.listdir()` | `/workspace/` → VFS API，其他 → 真实系统 |
| `os.scandir()` | 同上，返回 `_VFSScanEntry` 包装 |
| `os.stat()` | 同上，返回构造的 `stat_result` |
| `os.mkdir()` | `/workspace/` → VFS API |
| `os.makedirs()` | VFS API 带 `exist_ok` |
| `os.unlink()` | VFS API |
| `os.remove()` | VFS API |
| `os.rmdir()` | VFS API |
| `os.rename()` | VFS API（copy + delete） |
| `os.walk()` | 基于 `_vfs_listdir` 递归实现 |
| `os.path.exists()` | 调用 `_vfs_stat` |
| `os.path.isfile()` | 检查 `stat.is_dir` 标志 |
| `os.path.isdir()` | 同上 |
| `os.path.getsize()` | 从 stat 获取 size |

### pathlib

| 原始方法 | 替换后行为 |
|---------|-----------|
| `Path.exists()` | 重写 `_exists` 为 `os.path.exists` |
| `Path.is_file()` | 重写为 `os.path.isfile` |
| `Path.is_dir()` | 重写为 `os.path.isdir` |
| `Path.stat()` | 重写为 `os.stat` |
| `Path.lstat()` | 同 stat |
| `Path.iterdir()` | 封装 os.listdir |
| `Path.glob()` | 自定义实现（基于 iterdir + fnmatch） |
| `Path.rglob()` | 同上，递归 glob |
| `Path.read_text()` | open + read |
| `Path.read_bytes()` | open(read binary) |
| `Path.write_text()` | open + write |
| `Path.write_bytes()` | open(write binary) |
| `Path.mkdir()` | 调用 os.mkdir/makedirs |
| `Path.unlink()` | 调用 os.unlink |
| `Path.rename()` | 调用 os.rename |
| `Path.open()` | 调用内置 open |
| `Path.resolve()` | 路径拼接（不走真实 FS） |
| `Path.absolute()` | 返回当前路径 |
| `Path.__str__()` | 返回路径字符串 |
| `Path.__truediv__()` | 路径拼接 |
| `Path.home()` | 返回 `/workspace` |
| `Path.cwd()` | 返回当前工作目录 |
| `Path.expanduser()` | 不做展开 |

### shutil

| 原始函数 | 替换后行为 |
|---------|-----------|
| `shutil.copy()` | 读 VFS → 写 VFS |
| `shutil.copy2()` | 同上（不保留元数据）|
| `shutil.move()` | rename（跨文件系统时 copy+delete）|
| `shutil.rmtree()` | 递归删除 |
| `shutil.copytree()` | 递归复制 |

### 未 Hook 的（放行到真实文件系统）

`os.system()`、`subprocess.*`、`socket.*` 等不涉及文件操作的函数——**它们会被 seccomp 拦截**（OSError: Operation not permitted），所以不需要 hook。

## VFSFileIO — 文件对象实现

```python
class _VFSFileIO(io.RawIOBase):
```

实现了 IOBase 的全部接口：

| 方法 | 说明 |
|------|------|
| `read()` | 限速读取，大文件受 `_MAX_FILE_SIZE` 限制 |
| `write()` | 限速写入，超 EFBIG 抛异常 |
| `seek()` | 游标移动 |
| `tell()` | 当前偏移 |
| `truncate()` | 截断文件 |
| `close()` | 如果内容被修改，PUT 回 VFS API |
| `readline()` | 逐行读取 |
| `readlines()` | 全部行 |
| `writelines()` | 逐行写入 |

### 关键设计

- 文件内容在 `open()` 时全量读入内存，关闭时写回
- 写入不立即同步到 COS，在 `close()` 时才 PUT
- 支持 `with open(...) as f:` 上下文管理器
- 大文件写入受 `_MAX_FILE_SIZE`（100MB）保护

## 速率限制

```python
_read_bucket = _TokenBucket(1MB/s, burst=5MB)
_write_bucket = _TokenBucket(1MB/s, burst=2MB)
```

- 每次 read/write 调用时扣减对应的令牌
- 令牌不够时 `wait_and_consume` 阻塞等待
- 短时间（~5s）突增流量不超过 burst 容量
- 如果写入会导致文件超过 100MB，抛 `OSError(27)`

## seccomp BPF 配合

seccomp 在 bootstrap **之后**、用户代码**之前**应用：

```
bootstrap（有完整的文件操作能力）
    │
seccomp BPF 过滤（杀网络/ptrace/bpf 等）
    │
用户代码（受 seccomp + bootstrap 双层限制）
```

所以 user code 即使 `import os; os.listdir()` → bootstrap hook 到 VFS API → httpx Unix socket 通信 → seccomp 允许 Unix socket syscall。

如果 user code 尝试 `import socket; socket.socket()` → seccomp 返回 EPERM → `OSError: Operation not permitted`。

## 安全边界总结

| 层次 | 防护 |
|------|------|
| bwrap namespace | 进程/文件系统/网络隔离 |
| seccomp BPF | 白名单 ~156 个 syscall，其余 EPERM |
| VFS bootstrap | 文件操作重定向到 VFS，非 /workspace 限制读写 |
| token 鉴权 | 每个 sandbox 实例独立 32 位随机 token |
| Unix socket | 不走 TCP，无网络栈，零 SSRF |
| 速率限制 | 1MB/s 上下行，100MB 文件上限 |
| cap_eff 清空 | `PR_SET_NO_NEW_PRIVS` + capability bounding set 全 drop |

## 未覆盖的已知限制

- `os.sendfile()` — 未 hook，但在 FUSE 场景下才需要
- `mmap` — 未支持，FUSE 场景可以 mmap 文件（Phase 2）
- 文件内容全量读内存—大文件 (>10MB) 不走内存缓存，直接释放
- FUSE 自身的高性能特性（写缓存、readdirplus）需等 Phase 2
