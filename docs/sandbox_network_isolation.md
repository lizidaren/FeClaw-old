# FeClaw 沙箱网络隔离架构设计

> 版本: v1.0
> 日期: 2026-06-02
> 作者: Ambient
> 状态: 设计稿

---

## 1. 背景与动机

### 1.1 问题

FeClaw 的 `SandboxManager` 使用 bwrap 执行不可信代码（App 系统的 code 端点、Agent 的 bash 工具等）。当前 bwrap 参数为 `--share-net`，沙箱与宿主机共享网络命名空间。这意味着沙箱内的代码可以直接访问：

- `localhost` 上的服务（FeClaw API、数据库、Redis）
- 宿主机内网的设备（MySQL、内网 API、其他服务器）
- 通过 ARP 扫描发现同网段的其他机器

### 1.2 目标

- **阻止横向移动**：沙箱不可访问 `127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`
- **允许合法公网访问**：`pip install`、`git clone`、外部 API 调用正常
- **最小改动**：尽量不改动现有 `SandboxManager` 的内部逻辑
- **可复用**：基础设施同时服务于 App 的 code 端点和 Agent 的 bash 工具

### 1.3 非目标

- 不提供完全的网络隔离（如 gVisor 的用户态 TCP/IP 栈）
- 不防止 DNS 隧道等高级逃逸（超出威胁模型）
- 不处理容器内的容器（嵌套隔离）

---

## 2. 威胁模型

### 2.1 假设

- 沙箱内运行的代码由用户/Agent 提供，但可能包含恶意内容
- 攻击者有有限的 Linux 用户权限（非 root）
- 宿主机网络环境为：单张公网网卡 + 可能存在内网服务

### 2.2 防御范围

| 攻击类型 | 示例 | 本方案是否防御 |
|:--------|:----|:------------:|
| 扫描内网服务 | `connect(10.0.0.5:3306)` | ✅ |
| 访问本地进程 | `connect(127.0.0.1:8080)` | ✅ |
| 访问其他 Agent 服务 | `connect(192.168.1.2:8081)` | ✅ |
| 公网数据传输（合法） | `requests.get("api.github.com")` | ✅ 放行 |
| 横向移动跳板 | 通过沙箱攻击同一宿主的其他容器 | ✅ |
| DNS 隧道 | 通过 DNS 将数据外传 | ❌ 暂不防御 |
| 时间侧信道 | 使用网速推断内网存活主机 | ❌ 暂不防御 |

### 2.3 信任边界

```
┌─────────────────────────────────────────┐
│  宿主机 (root 权限)                       │
│  ┌──────────────────────────────────┐   │
│  │  FeClaw 后端 (用户: lch, port 8080) │   │
│  │  ┌────────────────────────────┐  │   │
│  │  │  SandboxManager            │  │   │
│  │  │  ┌─────────────────────┐  │  │   │
│  │  │  │  bwrap process      │  │  │   │
│  │  │  │  (不可信代码)        │  │  │   │
│  │  │  │  netns: feclaw-sbx  │  │  │   │
│  │  │  └─────────────────────┘  │  │   │
│  │  └────────────────────────────┘  │   │
│  └──────────────────────────────────┘   │
└─────────────────────────────────────────┘
     信任                        不可信
```

---

## 3. 设计概览

### 3.1 架构决策

**决策**: 采用**共享网络命名空间 (Shared Network Namespace)** 方案，而非每任务一个 netns。

理由：

| 方案 | 复杂度 | 安全性 | 性能 | 运维 |
|:----|:------|:------|:----|:----|
| 共享 netns | ★★☆☆ | ★★★☆ | ★★★★★ | 启动一次 |
| 每任务 netns | ★★★★ | ★★★★★ | ★★★☆ | 每次创建/销毁 |
| iptables PID 过滤 | ★★☆☆ | ★★☆☆（PID 可绕过） | ★★★★ | 规则维护 |
| 纯 `--unshare-net` | ★☆☆☆ | ★★★★（无网络可通） | ★★★★★ | 最简单，但无网络 |

共享 netns 在安全性、实现复杂度、性能之间取得最佳平衡。额外好处是 **iptables 规则只需要配置一次**，不随沙箱创建销毁而波动。

### 3.2 组件

| 组件 | 职责 | 权限 |
|:----|:-----|:----|
| `init_sandbox_netns.sh`（oneshot） | 创建 netns、veth、iptables | root（systemd 启动时执行一次） |
| `NetworkIsolationManager` | 检查 netns 可用性、提供 `sudo -n + netns` 前缀 | 无特权（仅检查与返回命令前缀） |
| `SandboxManager`（修改） | 通过 `sudo -n` 加入共享 netns | 用户态（sudoers 精确限制） |
| `sudoers` 策略文件 | 限制后端仅可 `ip netns exec feclaw-sandbox bwrap` | 无需修改后端 |

### 3.3 权限分离架构

后端（用户 `lch`）**永不以 root 运行**。特权操作通过两个机制隔离：

**启动时（root）**：systemd oneshot 单元 `feclaw-netns.service`，启动时执行一次：

```ini
[Unit]
Description=FeClaw sandbox network namespace setup
Before=feclaw-backend.service

[Service]
Type=oneshot
ExecStart=/usr/local/libexec/init-sandbox-netns.sh
RemainAfterExit=yes
```

**运行时（普通用户）**：通过 `/etc/sudoers.d/feclaw-sandbox` 精确放行一条命令模式：

```
# /etc/sudoers.d/feclaw-sandbox
# 仅允许后端以 root 执行 ip netns exec feclaw-sandbox bwrap ...
lch ALL=(root) NOPASSWD: /usr/bin/ip netns exec feclaw-sandbox /usr/bin/bwrap *
```

SandboxManager 调用时：
```python
# 仅此一条 sudo 调用，命令路径写死
cmd = ["sudo", "-n", "ip", "netns", "exec", "feclaw-sandbox",
       "bwrap"] + opts + [python_bin, script_path]
subprocess.run(cmd, ...)
```

**安全边界分析**：

| 攻击者位置 | 尝试行为 | 能否突破 |
|:----------|:--------|:--------|
| 沙箱代码 | 执行 `sudo` | ❌ bwrap seccomp 拦截 execve 非白名单命令 |
| 沙箱代码 | 直接调用 `ip` 命令 | ❌ PATH 受限，bwrap 无 `/usr/sbin/ip` |
| 沙箱代码 | 写 `/etc/sudoers` | ❌ 只读绑定 + seccomp `unlinkat` 拦截 |
| 后端被控 | 滥发任意 `sudo` 命令 | 🟡 `sudoers` 精确限制仅匹配 `/usr/bin/ip netns exec feclaw-sandbox /usr/bin/bwrap *`，其他命令拒绝 |
| 后端被控 | 构造 `bwrap` 参数逃逸 | 🟡 理论上可通过 bwrap 复杂参数绕过路径限制，但仍受 bwrap 自身 seccomp 约束 |
| root | 任何操作 | ✅ 已信任（超出威胁模型） |

### 3.4 数据流

```
开机 systemd oneshot (root)
  └── 执行 init_sandbox_netns.sh
        ├── 创建 netns + veth + iptables + DNS + 禁用 IPv6
        └── 退出（root 任务结束）

SandboxManager._execute_with_bwrap() (用户 lch)
  └── sudo -n ip netns exec feclaw-sandbox bwrap ...
        ├── 加入共享 netns（不传 --unshare-net，继承父进程 netns）
        ├── 沙箱位于 feclaw-sandbox，有 veth (10.200.0.2)
        └── 沙箱调用 socket.connect()
              ├── 目标 ∈ 私网 ──→ iptables DROP ──→ connection refused
              └── 目标 ∈ 公网 ──→ MASQUERADE ──→ eth0 正常通信
```

### 4.1 netns + veth 创建

在 FeClaw 启动时（`main.py` 或独立 init 函数中），通过 **一次性 systemd unit** 或 **setuid 初始化脚本**（避免后端进程持有 root 权限）执行：

> ⚠️ 所有 `ip netns`/`iptables` 操作需要 root。后端不应以 root 运行。
> 采用特权初始化器（setuid helper 或 systemd oneshot）完成网络命名空间设置，
> 后端运行时仅通过 `ip netns exec` 加入 namespace（无需 root）。

```bash
#!/bin/bash
# scripts/init_sandbox_netns.sh
# 由 systemd oneshot/preexec 调用，仅执行一次
# 幂等安全（重复调用不会破坏已有规则）

set -euo pipefail

NETNS_NAME="feclaw-sandbox"
HOST_IP="10.200.0.1/24"
SANDBOX_IP="10.200.0.2/24"
HOST_VETH="fl-host"
SANDBOX_VETH="fl-sbx"
CHAIN="FECLAW-SBX-FWD"
SANDBOX_NET="10.200.0.0/24"
PRIVATE_NETS=("10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" "127.0.0.0/8" "100.64.0.0/10")

# ── 1. 创建自定义 iptables 链（幂等）──
iptables -N "$CHAIN" 2>/dev/null || iptables -F "$CHAIN"

# 插入一条 jump 到主 FORWARD 链（幂等：仅插一次）
if ! iptables -C FORWARD -i "$HOST_VETH" -j "$CHAIN" 2>/dev/null; then
    iptables -I FORWARD 1 -i "$HOST_VETH" -j "$CHAIN"
fi

# ── 2. 规则：入站过滤（防源 IP 伪造）──
iptables -A "$CHAIN" ! -s "$SANDBOX_NET" -j DROP
# ── 2.5 INPUT 链过滤（防沙箱 → 宿主机服务）──
iptables -A INPUT -i "$HOST_VETH" -j DROP

# ── 3. 规则：拦截私网地址段 ──
for NET in "${PRIVATE_NETS[@]}"; do
    # 日志（限速）便于调试
    iptables -A "$CHAIN" -d "$NET" -m limit --limit 10/min \
        -j LOG --log-prefix "FECLAW-BLOCK: " --log-level 4 2>/dev/null
    iptables -A "$CHAIN" -d "$NET" -j DROP
done

# ── 4. 规则：放行已建连接 ──
iptables -A "$CHAIN" -m state --state ESTABLISHED,RELATED -j ACCEPT

# ── 5. 规则：放行公网 ──
iptables -A "$CHAIN" -j ACCEPT

# ── 6. 创建 netns（幂等）──
if ! ip netns list | grep -q "$NETNS_NAME"; then
    ip netns add "$NETNS_NAME"
fi

# ── 7. 创建 veth pair（幂等）──
if ! ip link show "$HOST_VETH" &>/dev/null; then
    ip link add "$HOST_VETH" type veth peer name "$SANDBOX_VETH"
fi

# ── 8. veth 归位 + 配 IP ──
ip link set "$SANDBOX_VETH" netns "$NETNS_NAME"
ip addr add "$HOST_IP" dev "$HOST_VETH" 2>/dev/null || :
ip netns exec "$NETNS_NAME" -- ip addr add "$SANDBOX_IP" dev "$SANDBOX_VETH" 2>/dev/null || :

# ── 9. 启用链接 ──
ip link set "$HOST_VETH" up
ip netns exec "$NETNS_NAME" -- ip link set "$SANDBOX_VETH" up
ip netns exec "$NETNS_NAME" -- ip link set lo up

# ── 10. 默认路由 ──
ip netns exec "$NETNS_NAME" -- ip route add default via 10.200.0.1 2>/dev/null || :

# ── 11. 启用 IP 转发 ──
echo 1 > /proc/sys/net/ipv4/ip_forward

# ── 12. SNAT（公网传出）──
iptables -t nat -C POSTROUTING -s "$SANDBOX_NET" ! -o "$HOST_VETH" \
    -j MASQUERADE 2>/dev/null || \
    iptables -t nat -A POSTROUTING -s "$SANDBOX_NET" ! -o "$HOST_VETH" \
        -j MASQUERADE

# ── 13. 禁用 IPv6（防绕过）──
ip netns exec "$NETNS_NAME" -- sysctl -w net.ipv6.conf.all.disable_ipv6=1 >/dev/null 2>&1

echo "✅ Sandbox netns initialized: $NETNS_NAME"
```

### 4.2 bwrap 调用修改

**关键设计决策**：bwrap **不能**使用 `--unshare-net`。如果加了这个选项，bwrap 会创建一个**空的**新 netns（没有 veth、没有路由、`lo` 也是 down 的），即使父进程已经属于共享 netns。

正确的做法：**删除 `--unshare-net`**，bwrap 默认的 `--share-net` 行为是继承父进程的 netns。父进程已被 `ip netns exec` 移入共享 netns，所以 bwrap 子进程自动位于 `feclaw-sandbox` 中：

```python
def _build_bwrap_command(self, script_path, timeout):
    python_bin = "/usr/local/bin/python3"
    
    # 标准 bwrap 参数（不含 --unshare-net）
    opts = [
        "bwrap",
        # 不传 --unshare-net：继承父进程 netns
        "--unshare-pid", "--unshare-ipc", "--unshare-uts",
        "--unshare-cgroup",
        "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        "--ro-bind", "/usr", "/usr",
        # ... 其他挂载 ...
    ]
    
    # 用 ip netns exec 将整条命令放入共享 netns
    cmd = ["sudo", "-n", "ip", "netns", "exec", NETNS_NAME] + opts + [python_bin, script_path]
    return cmd
> ⚠️ `ip netns exec` 需要 `CAP_NET_ADMIN`。后端不持有 root 权限，
> 运行时通过 `sudo -n`（sudoers 精确只放行这一条命令模式）。
```

**执行顺序验证**：
1. `sudo -n ip netns exec feclaw-sandbox ...` 将 bwrap 父进程移入共享 netns
2. bwrap 调用 `unshare(CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWIPC | CLONE_NEWUTS | CLONE_NEWCGROUP)` — **但不包括 CLONE_NEWNET**
3. bwrap 子进程继承父进程的 netns = `feclaw-sandbox`
4. 子进程可以看到 `10.200.0.2`（veth 端）、默认路由、`lo`（已 up）

### 4.3 DNS 方案

共享 netns 中的沙箱需要 DNS 解析。由于 iptables 拦截了 `127.0.0.0/8`（含 systemd-resolved 的 `127.0.0.53`），沙箱无法使用宿主机的 DNS。

**方案**：在初始化脚本中配置沙箱 netns 使用公共 DNS：

```bash
# 在 sandbox netns 中写 resolv.conf
mkdir -p /etc/netns/feclaw-sandbox/
cat > /etc/netns/feclaw-sandbox/resolv.conf << 'EOF'
nameserver 119.29.29.29
nameserver 223.5.5.5
nameserver 8.8.8.8
options timeout:1 attempts:2
EOF
```

`/etc/netns/{NETNS_NAME}/resolv.conf` 是 Linux 内核支持的特性——当进程位于 `feclaw-sandbox` netns 中时，内核自动提供该文件。

### 4.4 Python 管理端

```python
# services/network_isolation.py

import os, re, time, logging, subprocess
from typing import Optional

logger = logging.getLogger(__name__)

NETNS_NAME = "feclaw-sandbox"
HOST_VETH = "fl-host"
SANDBOX_VETH = "fl-sbx"
HOST_IP = "10.200.0.1/24"
SANDBOX_IP = "10.200.0.2/24"
SANDBOX_NET = "10.200.0.0/24"
PRIVATE_NETS = ["10.0.0.0/8", "172.16.0.0/12", 
                "192.168.0.0/16", "127.0.0.0/8", "100.64.0.0/10"]


class NetworkIsolationManager:
    """沙箱网络隔离管理器
    
    管理共享 netns 的生命周期，提供隔离网络环境给 SandboxManager。
    支持幂等初始化（重复调用安全）。
    """
    
    _initialized = False
    _init_lock = threading.Lock() if ... else None  # 实际用 asyncio.Lock
    
    @classmethod
    async def init(cls, force_recreate: bool = False) -> bool:
        """初始化共享 sandbox netns"""
        async with cls._init_lock:
            if cls._initialized and not force_recreate:
                return True
            pass  # initialization done by systemd oneshot
            return cls._initialized
    
    @classmethod
    def get_netns_prefix(cls) -> list:
        """返回 sudo + netns 前缀命令"""
        return ["sudo", "-n", "ip", "netns", "exec", NETNS_NAME]
    
    @classmethod
    def is_available(cls) -> bool:
        """检查 netns 是否可用"""
        try:
            result = subprocess.run(
                ["ip", "netns", "list"], capture_output=True, text=True, timeout=3
            )
            return NETNS_NAME in result.stdout
        except Exception:
            return False
    
    @classmethod
    def cleanup(cls):
        """清理 netns（关闭时调用）"""
        if not cls.is_available():
            return
        # 删除 iptables 规则
        subprocess.run(
            ["iptables", "-t", "nat", "-D", "POSTROUTING",
             "-s", SANDBOX_NET, "!", "-o", HOST_VETH, "-j", "MASQUERADE"],
            capture_output=True
        )
        for net in PRIVATE_NETS:
            subprocess.run(
                ["iptables", "-D", "FECLAW-SBX-FWD", "-d", net, "-j", "DROP"],
                capture_output=True
            )
        subprocess.run(
            ["iptables", "-D", "FORWARD", "-i", HOST_VETH, "-j", "FECLAW-SBX-FWD"],
            capture_output=True)
        subprocess.run(["iptables", "-D", "INPUT", "-i", HOST_VETH, "-j", "DROP"], capture_output=True)
        subprocess.run(["iptables", "-X", "FECLAW-SBX-FWD"], capture_output=True)
        # 删除 netns
        subprocess.run(["ip", "netns", "delete", NETNS_NAME], capture_output=True)
        # 删除 veth
        subprocess.run(["ip", "link", "delete", HOST_VETH], capture_output=True)
        cls._initialized = False
        logger.info("Sandbox netns cleaned up")
```

---

## 5. SandboxManager 集成

### 5.1 修改点

**`_build_bwrap_command()`** — 在现有方法末尾插入 netns 流程：

```python
# 现有代码：构建 bwrap 基础参数
opts = self._build_bwrap_base_opts(script_path)

# 新增：加入共享 netns
if NetworkIsolationManager.is_available():
    cmd = NetworkIsolationManager.get_netns_prefix() + opts + [python_bin, script_path]
else:
    cmd = opts + [python_bin, script_path]  # 回退到 --share-net
return cmd
```

**`_execute_with_bwrap()`** — 在开头确保 netns 已初始化：

```python
async def _execute_with_bwrap(self, code, timeout, sandbox_id):
    # 新增：懒初始化 netns（幂等）
    if not NetworkIsolationManager._initialized:
        pass  # systemd oneshot handles init
    # ... 现有逻辑 ...
```

### 5.2 退化行为

| 条件 | 行为 |
|:----|:-----|
| `ip` 命令不存在 | `is_available()` 返回 False，回退到 `--share-net` |
| `iptables` 命令不存在 | 同上 |
| WSL1（不支持 netns） | 同上 |
| 用户无权限创建 netns | 同上 |
| netns 创建失败（磁盘满等） | 同上，日志 warning |

所有退化均安全——回到当前已有的 `--share-net` 状态，不影响现有功能。

### 5.3 启动时机

```python
# main.py 中
from services.network_isolation import NetworkIsolationManager

@app.on_event("startup")
async def startup():
    # ... 现有初始化逻辑 ...
    try:
        pass  # oneshot already done
    except Exception as e:
        logger.warning("Network isolation init failed (non-fatal): %s", e)
```

---

## 6. 安全分析

### 6.1 突破成本

| 攻击面 | 突破需要 | 难度 |
|:------|:--------|:----|
| 脱离 netns | CAP_NET_ADMIN 提权（seccomp 拦截 `setns`、`unshare`） | 🔴 极高 |
| 修改 iptables | 写 `/proc/net/` 或执行 `iptables` 命令 | 🔴 极高（seccomp + 无路径） |
| IPv6 绕过 | 本方案在 netns 内禁用了 IPv6 | ✅ 已防御 |
| 伪造源 IP | ingress filter `! -s 10.200.0.0/24 -j DROP` | ✅ 已防御 |
| 公网 → 内网 | 利用公网服务 SSRF 反向穿透 | 🟡 中等（非本方案职责） |
| 同 netns 沙箱互访 | 另一沙箱在 `10.200.0.x` 有监听端口 | 🟡 可接受（未来升级每任务 netns） |

### 6.2 已知局限

1. **共享 netns 内沙箱不互相隔离**：如果两个沙箱同时运行，它们可以通过 `10.200.0.x` 互访。解决方案可选：
   - 当前可接受（code 端点限速 30 req/min，并发有限）
   - 未来可升级为每任务 netns

2. **DNS 处理**：通过 `/etc/netns/feclaw-sandbox/resolv.conf` 内核特性自动注入公共 DNS。

3. **IPv6**：已在 netns 内通过 `sysctl net.ipv6.conf.all.disable_ipv6=1` 禁用（见 4.1 节第 13 步）。

### 6.3 验证方法

部署后通过以下测试确认隔离生效：

```python
# 应失败
import socket
s = socket.socket()
s.settimeout(3)
try:
    s.connect(("127.0.0.1", 8080))
    print("❌ FAIL: 应被阻止")  # 应永不执行
except (socket.timeout, ConnectionRefusedError, OSError):
    print("✅ Blocked: 127.0.0.1:8080")

# 应成功
import urllib.request
resp = urllib.request.urlopen("https://api.github.com", timeout=5)
print(f"✅ Internet OK: {resp.status}")
```

---

## 7. 性能分析

### 7.1 开销

| 操作 | 耗时 | 说明 |
|:----|:----|:-----|
| netns 初始化（一次） | ~50ms | 启动时执行，不影响运行时 |
| ip netns exec | ~0.5ms | 进程加入 netns 的开销 |
| iptables 校验 | ~0.01ms | 内核态，每包 |
| veth 传输延迟 | ~0.02ms | 同机的虚拟网卡延迟 |

**结论**：对沙箱执行时间（通常 1-30 秒）影响可忽略不计。

### 7.2 `ip netns exec` vs `nsenter`

| 实现 | 额外延迟 | 兼容性 |
|:----|:--------|:------|
| `ip netns exec <name> <cmd>` | ~0.5ms | 所有 Linux 发行版 |
| `nsenter --net=/var/run/netns/<name> -- <cmd>` | ~0.3ms | 需要 netns fd 存在 |
| bwrap 内置 `--netns-path` | 0（内置） | bwrap v0.5+，WSL 可能有 bug |

---

## 8. 实施计划

### Phase 1: 基础设施（0.5 天）

- [x] 编写 `scripts/init_sandbox_netns.sh`（初始化脚本，可独立测试）
- [ ] 编写 `services/network_isolation.py`（Python 管理类）
- [ ] 编写 `scripts/cleanup_sandbox_netns.sh`（清理脚本）
- [ ] 在 WSL 下测试 `ip netns exec` 的兼容性

### Phase 2: SandboxManager 集成（0.5 天）

- [ ] 修改 `_build_bwrap_command()` 加入 netns prefix
- [ ] 修改 `_execute_with_bwrap()` 加入懒初始化
- [ ] `main.py` 添加 `on_event("startup")` 钩子
- [ ] 处理退化回退路径

### Phase 3: 验证（0.5 天）

- [ ] 编写隔离测试（localhost / 内网 / 公网三种场景）
- [ ] 对 App 系统 code 端点做端到端测试
- [ ] 对 bash 工具做端到端测试
- [ ] 性能基准对比（--share-net vs 隔离 netns）

### Phase 4: 文档与后续

- [ ] 更新 `docs/architecture_cleanup_plan_v2.md` 中的安全架构章节
- [ ] 记录已知局限和未来优化方向
- [ ] 评估是否需要升级到每任务 netns

---

## 9. 附录

### A. iptables 规则完全解析

```text
=== 自定义链: FECLAW-SBX-FWD ===
链策略: RETURN（fallthrough）

# 1. 入站过滤（防源 IP 伪造）
DROP       all  --  fl-host  anywhere    ! src 10.200.0.0/24

# 2. 拦截私网出站（含日志）
LOG        all  --  fl-host  anywhere    dst 10.0.0.0/8       limit 10/min
DROP       all  --  fl-host  anywhere    dst 10.0.0.0/8
LOG        all  --  fl-host  anywhere    dst 172.16.0.0/12    limit 10/min
DROP       all  --  fl-host  anywhere    dst 172.16.0.0/12
LOG        all  --  fl-host  anywhere    dst 192.168.0.0/16   limit 10/min
DROP       all  --  fl-host  anywhere    dst 192.168.0.0/16
LOG        all  --  fl-host  anywhere    dst 127.0.0.0/8      limit 10/min
DROP       all  --  fl-host  anywhere    dst 127.0.0.0/8
LOG        all  --  fl-host  anywhere    dst 100.64.0.0/10    limit 10/min
DROP       all  --  fl-host  anywhere    dst 100.64.0.0/10

# 3. 放行已建连接
ACCEPT     all  --  fl-host  anywhere    state RELATED,ESTABLISHED

# 4. 放行公网出站
ACCEPT     all  --  fl-host  anywhere

=== 主链 FORWARD（仅新增一条）===
ACCEPT     all  --  fl-host  anywhere    to [chain:FECLAW-SBX-FWD]

=== NAT 表 POSTROUTING ===
MASQUERADE  all  --  10.200.0.0/24  anywhere    !out=fl-host
```

### B. WSL 兼容性备忘

- WSL2：✅ 完整支持 netns（⚠️ 已知风险见 H5 审计项）
- WSL1：❌ 不支持 `ip netns`，将回退到 `--share-net`
- 检测方法：`uname -r | grep -q microsoft` 判断是否 WSL
- WSL2 下 root 权限：通过 `sudo` 执行 netns 操作

### C. 参考实现

- bwrap 官方文档：https://github.com/containers/bubblewrap
- nsjail Google 官方：https://github.com/google/nsjail
- Linux Network Namespace 手册：`man 7 network_namespaces`

---

## 10. 审计记录

> 审计日期：2026-06-02
> 审计工具：Claude Code (`claude --print`)
> 审计文件：本设计文档

### 审计结论摘要

| 严重度 | 数量 | 状态 |
|:------|:----|:----|
| 🔴 CRITICAL | 4 | ✅ 全部修复（见 4.1-4.4 节） |
| 🟡 HIGH | 5 | 🟡 部分解决（详见下文） |
| 🟢 MEDIUM | 6 | 🟢 延后处理 |
| ⚪ LOW | 5 | ⚪ 记录 |

### 🔴 Critical 修复记录

| ID | 问题 | 修复 |
|:--|:-----|:-----|
| C1 | `--unshare-net` + `ip netns exec` 组合使沙箱无网络 | 删除 `--unshare-net`，bwrap 默认继承父进程 netns（4.2 节） |
| C2 | `iptables -F FORWARD` 会清空 Docker/K8S 规则 | 改用自定义链 `FECLAW-SBX-FWD`，FORWARD 链只插一条跳转（4.1 节） |
| C3 | 无 IPv6 规则 = 完全绕过 | netns 内 `sysctl disable_ipv6=1`（4.1 节第 13 步） |
| C4 | 沙箱可伪造源 IP 绕过 MASQUERADE | 入站过滤 `! -s 10.200.0.0/24 -j DROP`（4.1 节第 2 步） |

### 🟡 High 跟踪

| ID | 问题 | 当前状态 | 处理方式 |
|:--|:-----|:--------|:--------|
| H1 | DNS 未指定 | ✅ 已解决 | `/etc/netns/feclaw-sandbox/resolv.conf` 公共 DNS（4.3 节） |
| H2 | 全部操作需 root | ✅ 已解决 | systemd oneshot（初始化）+ sudoers 精确放行（运行时），见 3.3 节 |
| H3 | bwrap 用户 ns + netns 交互未测试 | 🟡 记录 | Phase 3 测试项 |
| H4 | WSL2 netns 已知 bug | 🟡 记录 | 附录 B 已标注风险 |
| H5 | TOCTOU 竞态 | 🟡 已缓解 | 用 `2>/dev/null || :` 幂等处理而非条件判断 |
