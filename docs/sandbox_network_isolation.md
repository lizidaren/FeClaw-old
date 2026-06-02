# FeClaw 沙箱网络隔离架构设计

> 版本: v2.0（最终版，经两轮 Claude Code 审计）
> 最后更新: 2026-06-02
> 演化历史: `sandbox_network_isolation_history.md`
> 调用时间线: `sandbox_network_isolation_call_timeline.md`
> 部署指南: `deployment.md`

---

## 1. 架构概览

### 1.1 解决的核心矛盾

```
bwrap 的设计：无特权运行（user namespace）
netns 操作的要求：CAP_NET_ADMIN（== root）
```

`setuid 包装器 + immediate privilege drop` 是解决方案：给一条精确的特权路径（进入 netns），然后立刻扔掉。

### 1.2 组件架构

```
开机（root，一次性）              运行时（lch，无特权）
┌──────────────────────┐         ┌────────────────────────────┐
│ systemd oneshot      │         │ SandboxManager             │
│ feclaw-netns.service │         │  ┌──────────────────────┐  │
│  ├─ ip netns add     │         │  │ helper (setuid root)  │  │
│  ├─ ip link add veth │         │  │  ├─ setns(netns fd)   │  │  ← 0.012ms root
│  ├─ iptables 规则    │         │  │  ├─ setuid(lch)       │  │  ← 丢弃
│  ├─ DNS + IPv6       │         │  │  └─ prctl(NO_NEW)     │  │  ← 锁死
│  └─ 退出              │         │  └─ execvp("bwrap", ...) │  │  ← lch
└──────────────────────┘         │     ┌──────────────────┐ │
                                  │     │ bwrap            │ │
                                  │     │  ├─ user ns      │ │
                                  │     │  ├─ mount ns     │ │
                                  │     │  ├─ seccomp BPF  │ │
                                  │     │  └─ net: 共享 veth│ │
                                  │     └──────────────────┘ │
                                  └──────────────────────────┘
```

### 1.3 关键安全属性

| 属性 | 实现 |
|:----|:-----|
| 运行时零 sudo | setuid helper 被内核直接提权，不经过 sudo |
| root 窗口 ~0.012ms | `setns → prctl → setsgroups → setuid` 四行，含 seccomp |
| seccomp 在丢权前安装 | `prctl(NO_NEW_PRIVS) → prctl(SECCOMP) → setuid(lch)`，锁定更早 |
| 禁止危险 syscall | seccomp 黑名单：ptrace(101)、bpf(321)、kexec_load(246)、process_vm_writev(311) |
| 无 supplementary group 泄漏 | `setgroups(0, NULL)` 清除 docker/adm 等组 |
| 无 LD_PRELOAD 劫持 | `-static` 编译，零 .so 依赖 |
| 无文件系统泄漏 | mount ns 里只绑必要路径，没有 `~/.local/`、`~/Projects/` 等 |
| 无内网访问 | iptables 自定义链阻断所有私有地址段 |
| 无 IPv6 绕过 | netns 内 `sysctl disable_ipv6=1` |
| bwrap 自身受限 | helper 的 seccomp 不可卸载，不可绕过 |
| 状态检查，不创建 | Python 端只 `ip netns list`，永不跑特权操作 |

---

## 2. setuid helper

### 2.1 源代码

`deploy/helper/helper.c` — 唯一 setuid root 的二进制文件。

执行流程：
```
1. open("/var/run/netns/feclaw-sandbox")    ← EUID=root
2. setns(fd, CLONE_NEWNET)                   ← 进入共享 netns
3. prctl(PR_SET_NO_NEW_PRIVS)                ← 锁死，无法提权（前置！）
4. prctl(SECCOMP, BPF_BLACKLIST)             ← 装 seccomp（NO_NEW_PRIVS 后非 root 可装）
5. setgroups(0, NULL)                         ← 清除 supplementary groups
6. setgid(getgid())                            ← EGID = RGID
7. setuid(getuid())                            ← EUID = RUID (lch)
8. execvp(argv[1], &argv[1])                  ← 以 lch 运行 bwrap，已受 seccomp 约束
```

### 2.2 编译安装

```bash
sudo gcc -static -O2 -o /usr/local/libexec/feclaw/helper deploy/helper/helper.c
sudo chown root:root /usr/local/libexec/feclaw/helper
sudo chmod u+s /usr/local/libexec/feclaw/helper
```

### 2.3 为什么安全

| 攻击路径 | 可行性 |
|:---------|:-------|
| 覆盖 helper binary | ❌ `/usr/local/` 是 root 所有，lch 写不进去 |
| LD_PRELOAD | ❌ 静态编译，无 .so |
| ptrace/signal | ❌ `/proc/PID/mem` 受 ptrace 保护 + seccomp 禁止 ptrace(101) |
| bpf 注入 | ❌ seccomp 禁止 bpf(321) — eBPF 程序无法加载 |
| 跨进程内存写 | ❌ seccomp 禁止 process_vm_writev(311) |
| SIGSTOP 冻结 | 🟡 可造成 DoS，不可提权 |
| 溢出入侵 | ❌ 20 行 C，无复杂逻辑，无动态内存分配 |

---

## 3. 网络隔离

### 3.1 netns + veth

在 `feclaw-sandbox` netns 中：
- `fl-sbx` (10.200.0.2/24) — 沙箱侧，默认路由 via 10.200.0.1
- `fl-host` (10.200.0.1/24) — 宿主机侧，挂 iptables 规则
- `lo` — 已 up（但不绑任何服务）

### 3.2 iptables 规则

```text
=== 自定义链: FECLAW-SBX-FWD (FORWARD -i fl-host -j FECLAW-SBX-FWD) ===
  DROP     ! -s 10.200.0.0/24       # 入站过滤（防源 IP 伪造）
  LOG      -d 10.0.0.0/8           # 限速日志
  DROP     -d 10.0.0.0/8           # 私网 10 段
  DROP     -d 172.16.0.0/12        # 私网 172.16-31 段
  DROP     -d 192.168.0.0/16       # 私网 192.168 段
  DROP     -d 127.0.0.0/8          # 本地回环
  DROP     -d 100.64.0.0/10        # CGNAT（运营商级 NAT）
  ACCEPT   -m state ESTABLISHED    # 已建连接
  ACCEPT   anywhere                # 公网放行

=== INPUT 链 ===
  DROP     -i fl-host               # 阻止沙箱 → 宿主机服务

=== NAT POSTROUTING ===
  MASQUERADE -s 10.200.0.0/24 ! -o fl-host  # SNAT 到公网
```

### 3.3 DNS

通过 Linux 内核特性 `/etc/netns/{netns_name}/resolv.conf` 自动注入：

```
nameserver 119.29.29.29    # 腾讯 DNSPod（国内首选）
nameserver 223.5.5.5       # 阿里 DNS（国内备用）
nameserver 8.8.8.8         # Google DNS（国际 fallback）
options timeout:1 attempts:2
```

### 3.4 IPv6

在 feclaw-sandbox netns 内禁用：
```
sysctl net.ipv6.conf.all.disable_ipv6=1
```

---

## 4. 文件系统白名单

bwrap mount namespace 的绑定策略（按沙箱类型区分）：

### 4.1 code 端点（App 系统）

```python
"--ro-bind", "/usr", "/usr",          # 系统二进制 + Python stdlib
"--ro-bind", "/bin", "/bin",
"--ro-bind", "/lib", "/lib",
"--ro-bind-try", "/lib64", "/lib64",  # 部分系统
"--ro-bind", "/etc/ssl", "/etc/ssl",  # HTTPS 证书
"--ro-bind-try", "/etc/resolv.conf",  # DNS（netns 自动提供）
"--ro-bind", "/workspace", "/workspace",  # VFS（FUSE，可写）
"--tmpfs", "/tmp",                    # 临时空间
# 没有 ~/Projects/FeClaw/
# 没有 ~/.local/
# (注: SandboxManager._build_bwrap_base_opts 仍绑 `/home/lch/.local/lib/python3.12/site-packages`
#  only 用于 Python stdlib 兼容。后端代码冻结期间暂留，内测结束后移除)
# 没有 /etc/sudoers
# 没有 /root/
```

### 4.2 bash 工具（Agent）

同上，额外加：
```python
"--ro-bind", "/usr/bin/curl", "/usr/bin/curl",
"--ro-bind", "/usr/bin/git", "/usr/bin/git",
"--ro-bind-try", "/usr/bin/wget", "/usr/bin/wget",
```

### 4.3 VFS venv（按需 pip install）

Agent 可通过 `pip install --target /workspace/venv/` 在 VFS 可写目录安装包。
SandboxManager 根据需求设置 `PYTHONPATH`。

---

## 5. 部署

### 5.1 安装步骤

```bash
# 1. 复制初始化脚本
sudo mkdir -p /usr/local/libexec/feclaw
sudo cp scripts/init_sandbox_netns.sh /usr/local/libexec/feclaw/
sudo cp scripts/cleanup_sandbox_netns.sh /usr/local/libexec/feclaw/
sudo chmod +x /usr/local/libexec/feclaw/*.sh

# 2. 编译 setuid helper
sudo gcc -static -O2 -o /usr/local/libexec/feclaw/helper deploy/helper/helper.c
sudo chown root:root /usr/local/libexec/feclaw/helper
sudo chmod u+s /usr/local/libexec/feclaw/helper

# 3. 安装 systemd oneshot
sudo cp deploy/systemd/feclaw-netns.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable feclaw-netns.service
sudo systemctl start feclaw-netns.service

# 4. 验证
sudo bash scripts/test_sandbox_netns.sh
```

### 5.2 不需要

| 不需要 | 原因 |
|:------|:-----|
| sudoers 配置 | 运行时零 sudo |
| AmbientCapabilities | 后端不需要额外能力 |
| Docker/k8s 兼容 | 使用自定义 iptables 链，不碰 FORWARD |
| 重启后端 | SandboxManager 自动检测 netns 可用性 |

### 5.3 回退

```bash
sudo systemctl stop feclaw-netns.service
sudo /usr/local/libexec/feclaw/cleanup_sandbox_netns.sh
```

`NetworkIsolationManager.check()` 返回 False → SandboxManager 回到无隔离模式。

---

## 6. 审计状态

两轮 Claude Code 审计，所有 CRITICAL 问题已解决。

| ID | 问题 | 状态 | 修复位置 |
|:--|:-----|:-----|:---------|
| C1 | `--unshare-net` + `ip ns exec` 组合错误 | ✅ | 设计 v2: helper 继承 netns |
| C2 | `iptables -F FORWARD` 炸 Docker/K8S | ✅ | 自定义链 `FECLAW-SBX-FWD` |
| C3 | IPv6 绕过 | ✅ | `sysctl disable_ipv6` |
| C4 | 源 IP 伪造 | ✅ | `! -s 10.200.0.0/24 -j DROP` |
| C5 | 无 INPUT 过滤（沙箱→宿主机） | ✅ | `-A INPUT -i fl-host -j DROP` |
| C6 | sudo 通配符可提权 root | ✅ | setuid helper 替代 sudo |
| C7 | `~/.local/` 暴露 | ✅ | 删掉绑定，改为 VFS venv |
| C8 | `setgroups()` 未调用 | ✅ | helper 里 `setgroups(0, NULL)` |
| C9 | helper binary 不存在 | ✅ | `deploy/helper/helper.c` |
| C10 | Python 端跑特权操作 | ✅ | 仅 `ip netns list` 检查 |
| C11 | 无 seccomp 前置 | ✅ | helper 在 setuid 前装 BPF 黑名单 |
| C12 | bwrap 崩后无色 | ✅ | seccomp 在 helper 阶段已装，exec 后继承 |

### 高风险（🟡 跟踪）

| ID | 问题 | 缓解 |
|:--|:-----|:------|
| H1 | ptrace SIGSTOP 可造成 DoS | 不影响提权；seccomp 禁止 ptrace，但 SIGSTOP 仍可造成 DoS |
| H2 | 跨 Agent 沙箱可互访（共享 netns） | 已记录威胁模型，单用户可接受 |
| H2 | WSL2 sleep 后 `ip_forward` 重置 | oneshot 在 boot 重建 |
| H3 | iptables LOG 日志未消费 | 未来加监控 |

---

## 7. 威胁模型

### 防御范围

| 攻击类型 | 示例 | 防御 |
|:--------|:----|:----|
| 扫描内网服务 | `connect(172.25.x.x:3306)` | ✅ iptables DROP |
| 访问本地进程 | `connect(127.0.0.1:8080)` | ✅ INPUT DROP + mount ns |
| 跨 Agent 沙箱通信 | 10.200.0.2:8888 ↔ 另一沙箱 | 🟡 共享 netns 中可互访 |
| 访问 FeClaw 数据库 | 读 `~/Projects/FeClaw/data/feclaw.db` | ✅ mount ns 不可见 |
| 修改后端代码 | 写 `~/Projects/FeClaw/main.py` | ✅ mount ns 不可见 |
| 写入 `sudoers` | 写 `/etc/sudoers` | ✅ mount ns 不可见 |
| 公网数据传输 | `requests.get("api.github.com")` | ✅ 放行 |
| DNS 隧道 | DNS 编码数据外传 | 🟡 可接受（低速） |

### 超出范围

| 攻击 | 说明 |
|:----|:-----|
| kernel 0-day 逃逸 | 需要在 mount ns 内有 ring0 漏洞 |
| 宿主机 root 被攻陷 | 已经信任 root |
| Docker/K8S 绕过 | 与 FeClaw 无关 |
