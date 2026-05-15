# FUSE 集成预览（Phase 2）

## 当前的架构 vs FUSE 后的架构

### 现在（Phase 1 — Monkey Patch）

```
用户代码 open("/workspace/x")
    ↓ 被 hook 拦截
Python 层 _vfs_open() → _VFSFileIO 类
    ↓ httpx Unix socket
FeClaw 内部 VFS API → 缓存/COS
```

1. **只对 Python 有效** — 别的语言/工具不能用
2. **全量读入内存** — `open()` 时整个文件拉进 `_VFSFileIO`，大文件不友好
3. **维护成本高** — 需要维护 30+ hook 函数，漏一个就出 bug
4. **`os.walk()` 等是纯 Python 实现** — 性能不如内核的 `getdents64`

### FUSE 后（Phase 2 — 内核级透明代理）

```
用户代码 open("/workspace/x")
    ↓
内核 VFS 发现 FUSE 挂载点
    ↓ 发送 FUSE 请求
FUSE 守护进程 → 缓存 → COS
```

1. **所有程序都能用** — `cat`, `vim`, `ls`, `python`, `node`, `gcc` 全部透明
2. **按需读取** — 不需要全量读入内存，支持 range read
3. **零 hook 维护** — 不需要维护 Python 层的 hook 清单
4. **内核级缓存** — FUSE 支持 `attr_timeout`、`entry_timeout`、writeback cache

## 需要干的活

### 1. 安装依赖

```bash
sudo apt install libfuse3-dev fuse3
pip install pyfuse3
```

### 2. 新增文件

| 文件 | 作用 |
|------|------|
| `services/vfs_fuse_daemon.py` | FUSE 操作类（~400 行），实现 `getattr`/`readdir`/`open`/`read`/`write`/`create`/`unlink` 等回调 |
| `script/vfs_mount.py` | CLI 工具：手动挂载/卸载 VFS |

### 3. 修改文件

| 文件 | 改动 |
|------|------|
| `services/sandbox_manager.py` | `_build_bwrap_command` 改为 bind FUSE 挂载点，不再注入 `VFSBootstrap` |
| `services/sandbox_manager.py` | 删除 `VFSBootstrap` 类（~300 行），保留 `_SECCOMP_SETUP_CODE`、速率限制、token |
| `services/cache_manager.py` | 不需要改（FUSE 复用相同的缓存层）|
| `services/file_locker.py` | 不需要改 |
| `services/rate_limiter.py` | 不需要改 |
| `routers/sandbox.py` | 内部 VFS API 缩减（FUSE 接手后只需 mkdir/rmdir 等元数据操作）|
| `main.py` | 启动时自动挂载 FUSE 守护进程 |
| `config.py` | 加 `FUSE_MOUNT_DIR`, `FUSE_CACHE_TTL` 等配置 |

### 4. 清理

| 文件 | 操作 |
|------|------|
| `services/sandbox_manager.py` 中 VFSBootstrap 类 | **删除 ~300 行** |
| `services/code_analyzer.py` | 保留（预取逻辑对 FUSE 也有用）|

## 改动量估算

| 指标 | 值 |
|:----|:---:|
| 新增代码 | ~500 行（FUSE 类 + CLI） |
| 删除代码 | ~300 行（VFSBootstrap 类） |
| 修改文件 | ~5 个 |
| 新增文件 | ~2 个 |
| 外部依赖 | `pyfuse3` + `libfuse3-dev` |

## 不做 FUSE 的影响

现在 Phase 1 的 monkey-patch 已经功能完整，不搞 FUSE 也能用。缺点主要是：
- Python 之外的客户端（`cat`, `ls`）只能走 FeClaw API，不能透明访问
- 大文件全量读内存（但是有 100MB 上限挡着，实际影响不大）
- 维护 hook 清单

## 做 FUSE 的前提

1. FUSE 在 WSL2 上工作良好（需要验证）
2. pyfuse3 支持 Python 3.12（当前环境）
3. 有时间做调试（估计 3-5 天）

---

**建议**：先不搞 FUSE，等 WSL2 上 bwrap 冒烟测试通过、核心功能稳定跑起来之后再说。Phase 1 已经覆盖了 95% 的需求，FUSE 是锦上添花。
