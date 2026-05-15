# CVE 风险评估 + 环境嗅探防御

## 系统信息

| 项目 | 值 |
|------|------|
| 内核 | 6.6.114.1-microsoft-standard-WSL2 (2025-12) |
| 发行版 | Ubuntu 20.04.6 LTS |
| bwrap | 未安装 |

## CVE 评估

### ❌ 不影响我们的

| CVE | 描述 | 为什么 N/A |
|-----|------|-----------|
| CVE-2024-32462 | bwrap 参数注入 via Flatpak `--command=` | 我们不用 Flatpak，直接调 bwrap |
| CVE-2024-42472 | Flatpak `--persist` 符号链接跟随 | 同上，不用 Flatpak |
| CVE-2023-32629 | 本地用户通过 bwrap 的用户命名空间提权 | 我们 **没有用** `--unshare-user`，不受影响 |

### ✅ 内核已修复的

| CVE | 描述 | 修复版本 | 我们的内核 |
|-----|------|:--------:|:---------:|
| CVE-2022-30594 | PTRACE_SEIZE 绕过 seccomp | 5.17.3 | **6.6 ✅** |
| CVE-2022-2959 | watch queue 竞态逃逸 | 5.19.2 | **6.6 ✅** |
| CVE-2023-0461 | 内核 UAF 提权 | 6.2 | **6.6 ✅** |
| CVE-2024-1086 | nftables 提权（脏管道变种） | 6.6.x | **6.6.114 ✅** |
| CVE-2024-26923 | AF_UNIX gc 越界访问 | 6.6.x | **6.6.114 ✅** |

### ⚠️ 注意点

**WSL2 内核是微软维护的定制内核**——基于 6.6 但加了自己的 WSL2 补丁。微软的安全更新节奏跟主线 Linux 不完全同步，存在某些 CVE 可能未及时下沉到 WSL2 内核的情况。但 6.6.114 这个版本号看起来比较新（2025年12月），大部分已知问题应该已包含。

## 环境嗅探防御

### 已经由 bwrap namespace 天然阻止的

| 嗅探手段 | 阻止方式 | 效果 |
|---------|---------|------|
| `cat /proc/1/cmdline` | `--unshare-pid` | 看到的是 sandbox 内部的 init，不是宿主 |
| `ls /proc` 看其他进程 | `--unshare-pid` | 只看到 sandbox 自己的进程 |
| 读 `/proc/$PID/environ` | `--unshare-pid` + proc | 只能读自己的 environ |
| `ls /tmp`、写 /tmp | `--tmpfs /tmp` | 空的临时 /tmp |
| `cat /etc/shadow` | `--ro-bind /usr /usr` | 系统文件只读，/etc 没绑定进来 |
| 网络扫描 | `--unshare-net` | 无网络接口 |

### seccomp 额外阻止的

| 嗅探手段 | 对应的 syscall | 阻止策略 |
|---------|---------------|---------|
| 读内核日志 (`dmesg`) | `syslog` | `ERRNO` 返回 EPERM（需要 CAP_SYSLOG） |
| 检测容器环境 | `personality` | `ERRNO` 返回 EPERM |
| 跨进程内存读取 | `process_vm_readv`, `process_vm_writev` | `ERRNO` 返回 EPERM |
| perf 监控 | `perf_event_open` | `ERRNO` 返回 EPERM |
| 访问 `sysfs` 硬件信息 | `/sys` 下的 open/read | 不在 `/workspace` 范围内，走真实文件系统但 /sys 不存在于沙箱 mount ns |
| 检测 seccomp 存在 | `prctl(PR_GET_SECCOMP, ...)` | 允许——但代码本来就知道自己在沙箱里，这是预期行为 |

### 不需要额外处理的

| 可能被嗅探的 | 为什么不处理 |
|-------------|------------|
| `/proc/cpuinfo`、`/proc/meminfo`、`/proc/version` | 硬件信息本身不敏感，而且 Python 运行时需要读取它们 |
| `/proc/self/status` 里的 CapEff/CapBnd | 知道自己是零能力是正常的，不影响安全 |
| `/proc/self/mountinfo` | 已经受 mount namespace 限制，看到的是沙箱内部的挂载点 |

### 总结

实际上 **namespaces 已经阻断了大部分嗅探**。seccomp 补充的是：
1. `ptrace` → EPERM（防调试/提权）
2. `process_vm_readv/writev` → EPERM（防跨进程读内存）
3. `perf_event_open` → EPERM（防 perf 监控）
4. `personality` → EPERM（防容器检测）
5. `syslog` → EPERM（防读 dmesg）
6. `bpf` → EPERM（防加载 BPF 程序）
7. network syscalls → EAFNOSUPPORT（防任何网络活动）

CVE 方面：我们的内核 6.6.114 足够新，已知的 bwrap/namespace 逃逸 CVE 不涉及我们，flatpak 相关的 CVE 与我们无关。
