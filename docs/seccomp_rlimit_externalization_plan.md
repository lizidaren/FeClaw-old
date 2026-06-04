# Seccomp + Rlimit 外置重构计划

## 1. 动机

### 1.1 现状

当前所有 Python 代码通过 `sandbox.exec_code()` 执行时，`_SECCOMP_SETUP_CODE`（~50 行 Python）自动拼接到用户代码前：

```python
full_code = _SECCOMP_SETUP_CODE + "\n\n# === User Code ===\n" + code
# 写入 /tmp/sandbox_exec_{id}.py
# 执行: bwrap ... python3 /tmp/script.py
```

该代码负责：
- `prctl(PR_SET_NO_NEW_PRIVS)`（禁止提权）
- `cap_get_proc()` + `cap_clear_flag()` + `cap_set_proc()`（清理 effective caps — **已被移除**，详见 v1）
- `prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, prog)`（安装 seccomp 白名单）

### 1.2 问题

1. **每次多跑 50 行代码**：seccomp 设置是开销，纯属基础设施不应用户代码承担
2. **seccomp 加载时机晚**：Python 解释器启动后才装，解释器启动本身已有数十个 syscall 无保护
3. **Python 环境不稳定**：SyntaxWarning（已修）、libcap crash（已修），但这些 bug 只在 Python 环境中出现
4. **rlimit 只覆盖 subprocess 路径**：bwrap 路径没有资源限制（只有 `_make_preexec_fn` 回退路径有）

### 1.3 目标

将所有安全限制移出 Python 沙箱内部，改为由外围基础设施在 exec 用户代码之前施加：
- **seccomp BPF** → `bwrap --seccomp <fd>`
- **no_new_privs** → setuid helper（已有）
- **rlimit（内存/CPU/进程/文件描述符）** → setuid helper（新增）

## 2. 安全威胁分析

### 2.1 BPF 文件篡改（TOCTOU）

**Q**: 如果把 BPF 写到文件，攻击者可否中途篡改使 seccomp 失效？

**A**: **理论上可，实际上不可。**

```
我们写 /tmp/xxx.bpf → [时间窗] → bwrap 读 /tmp/xxx.bpf → 应用
                              ↑
                     宿主机恶意进程可篡改
```

风险在于 TOCTOU（Time-Of-Check-Time-Of-Use）。但有两个关键限制：

1. **宿主机非 root 用户无法打开其他用户的临时文件**（`/tmp` 有 sticky bit）
2. **我们可以完全规避文件系统暴露**

**解决方案**: 用匿名临时文件 + fd 传递，不给路径：

```python
f = tempfile.NamedTemporaryFile(delete=True, suffix='.bpf')
f.write(_SECCOMP_BPF)
f.flush()
opts += [f"--seccomp", str(f.fileno())]
subprocess.run(opts, ..., pass_fds=(f.fileno(),))
```

- 文件在 `open()` 后立即 `unlink()`（`delete=True`）
- 宿主机 `/proc/pid/fd/N` 可被同 uid 进程访问——但 `tempfile.NamedTemporaryFile(delete=True)` 在 close 时自动清理，bwrap 是短暂子进程，时间窗极窄
- **进一步加固**：可用 `O_TMPFILE`（Linux 3.11+），文件完全不存在于文件系统中，只通过 fd 访问

**结论**: 风险可控，fd 传递方案可接受。

### 2.2 rlimit fork 绕过

**Q**: 沙箱内进程可通过 fork 突破 RLIMIT_CPU 吗？

**A**: **可以，但有 NPROC 兜底，不是无限制。**

rlimit 的局限：

```
RLIMIT_CPU 是 per-process 计数器
  → fork 后子进程计数器归零
  → 攻击者：while(fork()) crunch(); // 每次 fork 续命 RLIMIT_CPU

防御：
  RLIMIT_NPROC = 64
    → 最多 fork 64 次
    → 64 × RLIMIT_CPU(30s) = 32 min 累积 CPU
    → 但后端整体超时（120s）中断整个操作

  RLIMIT_AS = 256MB
    → fork COW 但总量受限
    → 64 个 child 每个至少持有部分内存 → 爆 AS 上限后 fork 失败
```

**真实风险评定**: 低。攻击者需要突破 64 进程上限 + 256MB 内存限制 + 120s 后端超时。这是工程可接受的风险。

**长远方案**: cgroup v2（pids.max + cpu.max + memory.max）——比 rlimit 严格，不支持 fork 绕过。当前暂不实现。

### 2.3 沙箱内修改 rlimit

**Q**: 沙箱内进程是否能 `setrlimit()` 解除限制？

**A**: **不能。** `setrlimit()` 仅允许**降低**限制（对于非特权进程）。且 `PR_SET_NO_NEW_PRIVS` 阻止了任何提权路径。沙箱内 `soft <= hard`，永远不能升回去。

## 3. 具体方案

### 3.1 文件变更清单

| 文件 | 改动 |
|:-----|:-----|
| `deploy/helper/helper.c` | 新增 rlimit 应用函数，硬上限常量 + env 覆盖 |
| `services/sandbox_manager.py` | 新增 BPF 文件写入 + fd 传递；`_build_bwrap_base_opts()` 加 `--seccomp` |
| `services/sandbox/base.py` | 删除 `_SECCOMP_SETUP_CODE` 生成；保留 `_SECCOMP_BPF` 常量 |
| `services/sandbox_manager.py` | 删除 `exec_code()` 中的 `_SECCOMP_SETUP_CODE` 拼接 |
| `services/tools/bash_tools.py` | 无改动（纯使用方） |

### 3.2 setuid helper 修改

```c
// ========== 编译时硬上限常量 ==========
#define HARD_LIMIT_MEM_MB    1024   // 1GB — 超过此值即使 env 设置也无效
#define HARD_LIMIT_CPU_SEC   180    // 3分钟
#define HARD_LIMIT_NPROC     64     // 64 进程
#define HARD_LIMIT_NOFILE    256    // 256 文件描述符

// ========== 运行时读取 env（在 setns 后、drop priv 前）==========
unsigned long env_mem = get_env_ulong("FECLAW_RLIMIT_MEM_MB", 256);
unsigned long env_cpu = get_env_ulong("FECLAW_RLIMIT_CPU_SEC", 30);
unsigned long env_nproc = get_env_ulong("FECLAW_RLIMIT_NPROC", 32);
unsigned long env_nofile = get_env_ulong("FECLAW_RLIMIT_NOFILE", 128);

// 取 min(env, 硬上限)
unsigned long mem = min(env_mem, HARD_LIMIT_MEM_MB);
unsigned long cpu = min(env_cpu, HARD_LIMIT_CPU_SEC);
unsigned long nproc = min(env_nproc, HARD_LIMIT_NPROC);
unsigned long nofile = min(env_nofile, HARD_LIMIT_NOFILE);

// 应用
apply_rlimit(RLIMIT_AS,     mem * 1024 * 1024, RLIM_INFINITY);
apply_rlimit(RLIMIT_CPU,    cpu,               RLIM_INFINITY);
apply_rlimit(RLIMIT_NPROC,  nproc,             nproc);
apply_rlimit(RLIMIT_NOFILE, nofile,            nofile);
```

**执行时机**：在 `setns()` 后、`seccomp` 设置后、`setgroups/setgid/setuid` 之前。此时 helper 仍持有 CAP_SYS_RESOURCE（setuid 给予），可以设置硬上限。

**`get_env_ulong()` 辅助函数**：
```c
// 用安全的手动 env 解析（getenv + strtoul），不依赖任何外部库
static unsigned long get_env_ulong(const char *name, unsigned long default_val) {
    char *val = getenv(name);
    if (!val) return default_val;
    char *end = NULL;
    unsigned long result = strtoul(val, &end, 10);
    if (end == val || *end != '\0') return default_val;  // 非数字
    if (result == ULONG_MAX) return default_val;          // 溢出
    return result;
}
```

**`getenv()` 的安全问题**：

`getenv()` 受 `LD_PRELOAD` 等环境变量影响——但我们**静态编译** helper（`gcc -static`），不使用动态链接器，`LD_PRELOAD` 无效。同时 `clearenv()` 在 setns 后、`getenv` 前调用可以进一步清除非目标 env，但考虑到 helper 是静态编译，这个风险可控。

**完全防止的路径**：
1. 静态编译 → 无 `.dynamic`、无 `LD_PRELOAD`、无 `LD_LIBRARY_PATH`
2. `PR_SET_NO_NEW_PRIVS` → `execve` 无法提权
3. seccomp 黑名单 → `ptrace/bpf/kexec/process_vm_writev` 全部拦截
4. setuid(lch) → 彻底放弃特权，后续无法恢复

### 3.3 bwrap seccomp fd 传递

```python
def _build_bwrap_base_opts(self, script_path: str) -> List[str]:
    # … 现有 opts 初始化 …

    # BPF seccomp — 通过 fd 传递，避免 TOCTOU
    if self._seccomp_bpf:
        bpf_fd = self._write_seccomp_bpf()
        opts += [f"--seccomp", str(bpf_fd)]
        # fd 需要继承到子进程
        self._inherit_fds.add(bpf_fd)

    return opts


def _write_seccomp_bpf(self) -> int:
    """将 BPF 字节码写入匿名临时文件，返回 fd"""
    from services.sandbox.base import _SECCOMP_BPF
    f = tempfile.NamedTemporaryFile(delete=True, suffix='.seccomp')
    f.write(_SECCOMP_BPF)
    f.flush()
    # os.fstat 确认可读
    fd = f.fileno()
    os.set_inheritable(fd, True)  # 确保子进程可继承
    # 保存引用防止 gc 回收
    self._bpf_tempfile = f
    return fd
```

**`pass_fds` / `set_inheritable`**：

Python `subprocess.run()` 默认关闭所有 `close-on-exec` 的 fd。`--seccomp` fd 必须保持打开直到子进程 `exec bwrap`。需要：

```python
# 方案 A：显式传递
subprocess.run(cmd, pass_fds=(bpf_fd,), ...)

# 或方案 B：设置 inherit
os.set_inheritable(bpf_fd, True)
```

`NamedTemporaryFile(delete=True)` 在 close 时自动删除文件。但只要 fd 保持打开，即使文件已 unlink，bwrap 仍可通过 fd 读取内容（这是 Unix 语义）。

### 3.4 删除 `_SECCOMP_SETUP_CODE`

```python
# 改前 — exec_code()
full_code = _SECCOMP_SETUP_CODE + "\n\n# === User Code ===\n" + code

# 改后 — exec_code()
full_code = code  # 纯用户代码
```

同时删除 `services/sandbox/base.py` 中 `_SECCOMP_SETUP_CODE` 的生成代码（约 40 行）。保留 `_SECCOMP_BPF` 和 `_SECCOMP_BPF_B64` 供外部传递使用。

`_make_preexec_fn()` 的 preexec_fn 路径**保持不变**——它用于 subprocess 回退路径（bwrap 不可用/失败时），已经正确实现了 C 级别 rlimit + no_new_privs + seccomp。

### 3.5 改后整体架构

```
用户请求 → Agent 工具 → bash() → _exec_python() → exec_code()
                                                      │
                                                      ▼
                      sandbox_manager.py
                        ├── _write_seccomp_bpf()  ← 写 BPF → fd
                        ├── _build_bwrap_base_opts()
                        │     ├── bwrap --die-with-parent --unshare-*
                        │     ├── --ro-bind /usr /usr
                        │     ├── --ro-bind /tmp/feclaw-fuse/public /public
                        │     ├── --seccomp 7           ← 通过 fd 传递
                        │     └── --bind sandbox-fuse /workspace
                        │
                        ▼
              setuid helper（外部进程）
                1. setns(CLONE_NEWNET)       ← 进入隔离 netns
                2. getenv("FECLAW_RLIMIT_*") ← 读配置（静态编译）
                3. setrlimit(AS/CPU/NPROC/NOFILE) ← 资源限制
                4. no_new_privs              ← 禁止提权
                5. seccomp blacklist         ← 黑名单 BPF
                6. setgroups/setgid/setuid   ← 放弃特权
                7. execv bwrap               ← 进入 sandbox
                        │
                        ▼
              bubblewrap（沙箱）
                ├── --die-with-parent    ← 父进程死子进程也死
                ├── --seccomp <fd>       ← 白名单 BPF（Python 启动前已加载）
                ├── 文件系统隔离
                └── 网络已由 helper netns 隔离
                        │
                        ▼
              沙箱内 Python
                纯用户代码，无前缀
                setrlimit() 只能降低不能提高
                no_new_privs 已锁死
```

### 3.6 「破窗」情况：两种执行路径全面对比

| 安全层 | 改前（bwrap） | 改后（bwrap） | 改前（subprocess） | 改后（subprocess） |
|:-------|:-------------|:-------------|:------------------|:------------------|
| 文件系统隔离 | bwrap bind mount ✅ | 不变 ✅ | 无隔离 ❌ | 不变 ❌ |
| 网络隔离 | helper setns ✅ | 不变 ✅ | 无隔离 ❌ | 不变 ❌ |
| seccomp BPF | Python 内部加载 ⚠️ | `--seccomp` 外部加载 ✅ | preexec_fn ✅ | 不变 ✅ |
| no_new_privs | Python 内部 ⚠️ | helper 内部 ✅ | preexec_fn ✅ | 不变 ✅ |
| rlimit | 无 ❌ | helper 内部 ✅ | preexec_fn ✅ | 不变 ✅ |

> subprocess 回退路径的安全水平**不变**（已有 preexec_fn => 已经够用）。  
> bwrap 路径的安全水平**全面提升**（rlimit 新增，seccomp 时机提前，开销降低）。

## 4. 实施步骤

1. **helper.c**: 添加 `get_env_ulong()` + rlimit 应用函数 + 编译安装
2. **sandbox_manager.py**: 添加 `_write_seccomp_bpf()` + `--seccomp <fd>` + `pass_fds`
3. **sandbox/base.py**: 删除 `_SECCOMP_SETUP_CODE` 生成 block
4. **sandbox_manager.py**: 删除 `exec_code()` 中的 `_SECCOMP_SETUP_CODE` 拼接
5. **测试**: 验证 seccomp 仍在工作、rlimit 生效、SyntaxWarning 消失
6. **提交**: `git commit`

## 5. 未覆盖/未来工作

- **cgroup v2**：彻底解决 fork 炸弹 + CPU 限制绕过（当前 NPROC 兜底已够）
- **subprocess 回退路径的 rlimit**：可通过 `_make_preexec_fn()` 读取同一组 env 实现，当前优先级低
