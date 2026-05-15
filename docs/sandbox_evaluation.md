# 沙箱执行方案评估报告

> 2026-05-15 | 评估目标：安全执行 Python 代码 + VFS 原生文件访问体验

---

## 需求拆解

- ✅ **安全**：代码不能在宿主机裸跑，要有进程/文件系统级隔离
- ✅ **感知原生**：代码感觉就像在用本地文件系统，无需手动调 VFS API
- ✅ **VFS 透明代理**：所有文件操作自动路由到 VFS（COS 存储）
- ✅ **资源限制**：CPU、内存、文件描述符、进程数可控

---

## 方案一：Monkey-patching（劫持 builtins + os 模块）

### 原理

在子进程启动前，先注入一个 hook 层，把 Python 层面的所有文件操作劫持到 VFS：

```python
# 注入代码（放在用户代码之前执行）
import builtins
_real_open = builtins.open

def _vfs_open(file, mode='r', ...):
    if _is_vfs_path(file):
        return _vfs_open_impl(file, mode, ...)
    return _real_open(file, mode, ...)

builtins.open = _vfs_open
# 同样的方式劫持 os.open, os.listdir, os.stat, pathlib...
```

### 需要劫持的 API 覆盖面

| 层面 | 函数/方法 | 难度 |
|------|-----------|:----:|
| `builtins` | `open()` | ⭐ 简单 |
| `os` | `open`, `listdir`, `scandir`, `walk`, `stat`, `lstat`, `mkdir`, `makedirs`, `unlink`, `remove`, `rmdir`, `rename`, `replace`, `chdir`, `getcwd`, `access`, `exists` | ⭐⭐ 中等 |
| `os.path` | `exists`, `isfile`, `isdir`, `abspath`, `relpath`, `join`（路径计算） | ⭐⭐ 中等 |
| `pathlib` | `Path.open`, `Path.read_text`, `Path.write_text`, `Path.exists`, `Path.iterdir`, `Path.glob`, `Path.mkdir`, `Path.unlink`... | ⭐⭐⭐ 多 |
| `shutil` | `copy`, `copy2`, `move`, `rmtree`, `copytree` | ⭐⭐ 中等 |
| `io` | `FileIO`, `open` 等底层 | ⭐⭐ 中等 |
| `tempfile` | `NamedTemporaryFile`, `mkstemp`, `mkdtemp` | ⭐ 简单 |

### 评价

| 维度 | 评分 | 说明 |
|------|:----:|------|
| **VFS 原生感** | ⭐⭐⭐⭐⭐ | 代码完全无感，就像本地文件系统 |
| **安全性** | ⭐ | **极易被绕过**——C extension、ctypes、`os.posix.open()` 等底层调用完全不受 Python 级 hook 影响 |
| **完整性** | ⭐⭐ | 总有漏 hook 的路径，如 `mmap`, `ioctl`, C-level `FILE*` 操作 |
| **实现复杂度** | ⭐⭐⭐ | 中等，但要全覆盖很麻烦，且需要维护更新 |
| **依赖** | 无 | 纯 Python，零依赖 |

### 结论

**本方案不能单独作为安全隔离手段**。但对于"VFS 透明代理"这个需求，它是一个很自然的补充层——用于给已隔离的进程提供 VFS 感知。

> ✅ 适合作为「子进程内部」的 VFS 代理层，但不是安全屏障。

---

## 方案二：WebAssembly（Pyodide / wasmtime）

### A) Pyodide（浏览器端运行 Python）

- CPython 编译为 WASM，运行在浏览器或 Node.js 的 WASM 引擎中
- 预置了 Pandas、NumPy、Matplotlib 等数据科学生态

**问题**：
- ❌ 所有 C extension **必须重新编译至 WASM**（没编译的用不了）
- ❌ 子进程 / 线程模型受限（WASM 无 `fork`）
- ❌ 与外界交互只能通过 JavaScript bridge
- ❌ 600MB+ 的 WASM 二进制体积
- ❌ VFS 映射到 COS 需要额外 FUSE 或 JS bridge

### B) Wasmtime + WASI（系统级 WASM 运行时）

- WASI 提供了文件系统、网络等系统接口
- 通过 WASI preview2 的 `filesystem` 接口可以劫持到自定义后端

**可用 Python 运行时**：
- `wasmtime-py` + `python3-wasm`（CPython 编译为 WASM）
- Chrome's `wasi-sdk` + CPython WASM build

**问题**：
- ❌ Python WASM build 对 C extensions 支持差
- ❌ `pip install` 不工作（需要预编译 wheel，但 wheel 通常是原生 .so）
- ❌ 部分标准库不可用（`subprocess`, `ctypes`, `multiprocessing`, `socket` 等受限）
- ❌ 性能比原生 CPython 差 30-50%
- ❌ 启动延迟大（WASM 实例化 + Python 初始化 ~500ms-2s）

### 评价

| 维度 | 评分 | 说明 |
|------|:----:|------|
| **安全性** | ⭐⭐⭐⭐⭐ | WASM/沙箱天然隔离内存和执行 |
| **VFS 原生感** | ⭐⭐⭐ | 可通过 WASI filesystem 接口实现，但 Python 层标准库对 WASI 支持有限 |
| **兼容性** | ⭐ | C extensions 基本不兼容，标准库残缺 |
| **实现复杂度** | ⭐⭐⭐⭐ | 需维护 Python WASM build + 构建 VFS WASI 适配层 |
| **依赖** | wasmtime | 需安装 |
| **WSL2 可行性** | ⚠️ 可运行但效果差 | 无 KVM 加速，WASM 性能更差 |

### 结论

**对 FeClaw 来说太重了**。FeClaw 跑的是 Agent 生成的随机 Python 脚本，很可能需要 `pip install` 或用到标准库扩展，WASM 的兼容性会成为巨大障碍。

> ❌ 不推荐，除非对安全有极端要求且代码生态完全可控。

---

## 方案三：Docker 容器

### 架构

```
主进程 → `docker run --rm`
    ├── 挂载 VFS 为只读卷（或通过 FUSE 挂载）
    ├── seccomp 策略（杀死危险 syscall）
    ├── Capabilities 白名单（CAP_NET_RAW 等全去掉）
    ├── memory/cpu cgroup 限制
    └── --read-only rootfs（只读根文件系统）
```

### 评价

| 维度 | 评分 | 说明 |
|------|:----:|------|
| **安全性** | ⭐⭐⭐⭐⭐ | 容器 + seccomp + cgroup + capabilities drop，业界标准隔离 |
| **VFS 原生感** | ⭐⭐⭐⭐ | 挂载卷 + FUSE 实现 VFS 透明访问 |
| **兼容性** | ⭐⭐⭐⭐ | 容器里就是标准 Python 环境，`pip install`、C extensions 全兼容 |
| **启动速度** | ⭐⭐⭐ | 首次 ~3s，预热后 ~1s |
| **实现复杂度** | ⭐⭐⭐ | 需 Docker 环境 + seccomp 配置 + 镜像管理 |
| **依赖** | Docker | ❌ 当前未安装 |

### 问题

- **Docker Desktop 在 WSL2 上需要额外安装**（可以通过 WSL2 的 Docker engine 直接跑）
- 需维护专用 Python 镜像（预装 FeClaw 需要的库）
- 跨发行版需要处理路径兼容性

### 结论

**成熟、安全、兼容性好**，但需要安装 Docker，有一定启动开销。

> ✅ 推荐作为长期方案。

---

## 方案四：bubblewrap（轻量 Linux namespace 沙箱）

### 架构

```bash
bwrap --ro-bind /usr /usr \
      --ro-bind /lib /lib \
      --proc /proc \
      --tmpfs /tmp \
      --bind /tmp/sandbox/{user_id}/vfs /workspace \
      --unshare-net \
      --seccomp 10 \
      --cap-drop ALL \
      python3 script.py
```

bubblewrap 是 Flatpak 底层使用的轻量沙箱，只依赖 Linux namespace + seccomp。

### 评价

| 维度 | 评分 | 说明 |
|------|:----:|------|
| **安全性** | ⭐⭐⭐⭐ | namespace + seccomp + capabilities drop，隔离性好 |
| **VFS 原生感** | ⭐⭐⭐⭐ | bind mount 目录，代码看到的就是 /workspace，直接 open |
| **兼容性** | ⭐⭐⭐⭐⭐ | 标准 Linux 环境，pip install、C extensions 都兼容 |
| **启动速度** | ⭐⭐⭐⭐⭐ | 几乎零延迟（10-50ms）|
| **实现复杂度** | ⭐⭐ | 简单，配置几个 mount 参数就行 |
| **依赖** | `bubblewrap` | apt install bubblewrap（未安装） |

### 相比 Docker 的优势

| 项目 | Docker | bubblewrap |
|------|--------|------------|
| 启动时间 | ~1-3s | ~10-50ms |
| 镜像管理 | 需要 | 不需要（复用宿主环境） |
| daemon 依赖 | dockerd | 无 |
| 安装/配置 | 复杂 | `apt install bwrap` |

### 问题

- 共享宿主机内核，利用内核漏洞可以逃逸（但概率低于裸跑）
- 需要 `sudo` 或 `setuid` 二进制（bubblewrap 默认以 setuid root 方式安装）
- WSL2 上支持 namespace，但 `--unshare-net` 在 WSL2 中可能受限

### 结论

**最适合 FeClaw 的中间路线**——接近容器的安全性，但轻量到几乎无感。

> ✅ **强烈推荐**，作为主方案。

---

## 方案五：FUSE 文件系统

### 架构

```
┌─────────────┐     FUSE 内核模块     ┌──────────────┐
│  任何进程    │ ◄──────────────────► │  FUSE 守护进程 │ ◄── COS API
│  open /tmp/  │                      │  vfs-fuse.py   │
│  vfs/a.txt   │                      │  从 COS 懒加载  │
└─────────────┘                      └──────────────┘
```

### 评价

| 维度 | 评分 | 说明 |
|------|:----:|------|
| **VFS 原生感** | ⭐⭐⭐⭐⭐ | 最接近原生——`ls`, `cat`, `open()` 全走内核 VFS 层 |
| **安全性** | ⭐⭐⭐ | 文件访问走 FUSE，但仍需配合 bubblewrap 做进程隔离 |
| **兼容性** | ⭐⭐⭐⭐⭐ | 任何二进制、任何语言都可直接访问 |
| **启动速度** | ⭐⭐⭐⭐ | 常驻进程，无延迟 |
| **实现复杂度** | ⭐⭐⭐⭐ | 需要实现 FUSE 回调（readdir, getattr, open, read, write...） |
| **缓存/COS** | ⭐⭐⭐ | 需要自己实现懒加载 + 写入回刷 |

### 可用 Python 库

- `fusepy`、`pyfuse3`、`llfuse`（Python binding for libfuse3）
- 系统已安装 `libfuse2`

### 结论

**理想的 VFS 传输层**——跟 bubblewrap 是可以完美配合的：

```
bubblewrap + FUSE 挂载 = 安全隔离 + 透明 VFS 访问
```

> ✅ 推荐与 bubblewrap 配合使用。

---

## 方案六：混合方案（★ 推荐）

结合 monkey-patching + FUSE + bubblewrap：

```
┌─────────────────────────────────────────────────┐
│  bubblewrap（进程隔离）                          │
│  ├── --unshare-net（无网络）                    │
│  ├── --seccomp /path/to/seccomp.bpf（限制 syscall）│
│  ├── --cap-drop ALL（无特权）                    │
│  ├── memory/cpu ulimit                          │
│  └── FUSE 挂载到 /workspace（VFS 透明访问）      │
│      └── Python monkey-patch（二次兜底）          │
│          ├── builtins.open → _vfs_open          │
│          ├── os.listdir → _vfs_listdir          │
│          └── pathlib.Path → _vfs_path             │
└─────────────────────────────────────────────────┘
```

### 为什么是三层？

| 层 | 解决的问题 | 备注 |
|----|-----------|------|
| **bubblewrap** | 进程/文件系统/网络隔离 | 主安全屏障 |
| **FUSE** | VFS 透明文件访问 | 让所有工具（`ls`, `cat`）都能访问 |
| **monkey-patch** | Python 层兜底 | FUSE 失败时的 fallback，外加 `pip install` 等写操作也能重定向 |

---

## 实施路线图

### Phase 1：立即可用（1-2天）

先用 **monkey-patching + subprocess** 快速替换当前沙箱：
- 在子进程中注入 hook 层
- 所有文件操作走 VFS（通过 COS API）
- 加上 CPU/memory ulimit（当前已有）
- **安全性提高有限，但 VFS 原生感有了，而且消除了 3 个 HIGH 问题中的 2 个**

### Phase 2：中期加固（3-5天）

安装 **bubblewrap** + 用 `--bind` 来限制文件系统视野：
- `apt install bubblewrap`
- 只给子进程暴露 `/workspace`（VFS 文件）、`/usr/lib/python3*`（标准库）
- 其余全部不可见
- 配合 seccomp 限制危险 syscall

### Phase 3：最终形态（1-2周）

如果需求大，再上 **FUSE 文件系统**：
- 用 `fusepy` 或 `pyfuse3` 实现 COS-backed FUSE 文件系统
- 懒加载、写入回刷、缓存
- 跟 bubblewrap 配合，让子进程直接看到 VFS 挂载点

---

## 总结

| 方案 | 安全性 | VFS 原生感 | 兼容性 | 实现难度 | 推荐 |
|------|:----:|:---------:|:-----:|:-------:|:---:|
| Monkey-patch 纯软方案 | ❌ | ⭐⭐⭐⭐⭐ | ⭐⭐⭐⭐⭐ | ⭐⭐ | Phase 1 |
| WebAssembly | ⭐⭐⭐⭐⭐ | ⭐⭐ | ❌ | ⭐⭐⭐⭐⭐ | ❌ |
| Docker | ⭐⭐⭐⭐⭐ | ⭐⭐⭐⭐ | ⭐⭐⭐⭐ | ⭐⭐⭐ | 备选 |
| **bubblewrap** | ⭐⭐⭐⭐ | ⭐⭐⭐⭐ | ⭐⭐⭐⭐⭐ | ⭐⭐ | **★ 最佳** |
| FUSE 文件系统 | ⭐⭐⭐ | ⭐⭐⭐⭐⭐ | ⭐⭐⭐⭐⭐ | ⭐⭐⭐⭐ | Phase 3 |
| **混合方案** | ⭐⭐⭐⭐⭐ | ⭐⭐⭐⭐⭐ | ⭐⭐⭐⭐⭐ | ⭐⭐⭐⭐ | **最终目标** |

### 我的推荐

走三步渐进式：

1. **这周做** → Phase 1：monkey-patch + subprocess（快速修掉 3 个 HIGH，实现 VFS 透明）
2. **下周做** → Phase 2：装 bubblewrap 做进程隔离（真正安全）
3. **有时间做** → Phase 3：FUSE 挂载（极致原生体验）

要不要先从 Phase 1 开始？我可以写一个实现方案。
