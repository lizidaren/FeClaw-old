# 沙箱网络隔离：架构演化历程与最终方案

> 总结自 2026-06-02 的讨论 (17:00-20:35)

---

## 起点：为什么需要网络隔离

App 系统有 `type: "code"` 端点，在 bwrap 沙箱中执行不可信 Python 脚本。当时 bwrap 用的是 `--share-net`（与宿主机共享网络栈），沙箱可以自由访问：
- `127.0.0.1:8080` — FeClaw 后端 API
- `172.25.x.x` — WSL2 宿主 IP 上的服务
- `192.168.x.x` — 宿主机内网设备（WiFi 路由器、NAS 等）

**需要防御：横向移动（沙箱→宿主机/内网），同时允许公网访问（pip install、git clone、API 调用）**

---

## 第一版方案（17:00）：共享 netns + iptables

```
宿主机 netns         feclaw-sandbox（共享 netns）
┌────────────┐       ┌─────────────────────┐
│ backend    │       │ bwrap（ip netns exec）│
│ fl-host    │═══════│ fl-sbx (10.200.0.2) │
│ (10.200.1) │ ipt   └─────────────────────┘
└────────────┘       DROP: 私网 10/172.16/192.168/127/100.64
                     ACCEPT: 公网任意
```

### 设计文档 + Claude Code 审计 → 4 个 Critical 问题

| 问题 | 修复 |
|:----|:-----|
| C1: `--unshare-net` + `ip netns exec` 组合错误——bwrap 先加入共享 netns，然后 unshare 创建空 netns | **删掉 `--unshare-net`**，bwrap 默认继承父 netns |
| C2: `iptables -F FORWARD` 清空所有转发规则（炸 Docker/K8S） | 改用**自定义链** `FECLAW-SBX-FWD` |
| C3: 无 IPv6 规则 = 全量绕过 | netns 内 `sysctl disable_ipv6` |
| C4: 沙箱可伪造源 IP | ingress filter `! -s 10.200.0.0/24 -j DROP` |

### 第二版审计 → 新问题

| 问题 | 修复 |
|:----|:-----|
| 无 INPUT 过滤：沙箱可达 `10.200.0.1:8080` | `-A INPUT -i fl-host -j DROP` |
| `ip netns exec` 需要 root，后端不能跑 root | 加 `sudo -n` |
| Python 代码里有 init 路径试图提权 | 删掉 Python init，全交给 systemd oneshot |

---

## 第一版运行时方案（17:25）

```
开机: systemd oneshot (root) → netns + veth + iptables

运行时:
  backend (lch)
    └── sudo -n ip netns exec feclaw-sandbox bwrap ...  ← 通过 sudoers 放行
```

### 安全审计（你，20:30）→ 致命问题

**问题**：`sudo NOPASSWD + bwrap *` 通配符。攻击者拿到 `lch` shell 后：

```bash
# 一行命令获得 root
sudo ip netns exec feclaw-sandbox bwrap --bind / / -- /bin/bash
# bwrap 内部 EUID=root，可以写 /etc/sudoers
echo "lch ALL=(ALL) NOPASSWD: ALL" >> /etc/sudoers
# 退出 bwrap，lch 就是 sudo 全权限
sudo -s  # 现在是 root
```

**本质矛盾**：
```
bwrap 的设计：无特权运行（user namespace）
ip netns exec 的要求：CAP_NET_ADMIN（特权操作）
如果用 sudo 把两者绑在一起 → 破坏了 bwrap 的无特权安全模型
```

---

## 最终方案（20:35）：setuid 包装器 + privilege drop

```
┌──────────────┐
│ helper (setuid root)
│ C 程序，仅执行一条路径：
│   1. setns(CLONE_NEWNET) → 进入 feclaw-sandbox
│   2. setuid(lch) → 丢弃 root 权限（关键！）
│   3. prctl(NO_NEW_PRIVS) → 锁死无法提权
│   4. exec("bwrap", args)
│
│ 特权限定：只有 "进入 netns" 这一件事
└──────┬───────┘
       │ 无 sudo，无通配符
       ▼
┌──────────────┐
│ bwrap (UID=lch)
│ ┌──────────────┐
│ │ user namespace │
│ │ mount ns       │
│ │ 文件系统白名单  │
│ │ seccomp BPF    │
│ │ net：共享 fl-sbx│
│ │ (10.200.0.2)   │
│ └──────────────┘
└──────────────┘
```

### 为什么这解决了根本矛盾

| 版本 | 运行时权限 | 攻击者拿到 lch shell 后 |
|:----|:----------|:---------------------|
| sudo + bwrap * | bwrap 以 **root** 运行 | 命令行做跳板直接 root |
| setuid helper | bwrap 以 **lch** 运行 | 只有 helper 进入 netns 的能力，无任何文件系统权限提升 |

### 文件系统白名单

bwrap mount namespace 里**只绑需要的路径**：

```
✅ 系统二进制: /usr, /bin, /lib
✅ Python 标准库: /usr/lib/python3.12
✅ HTTPS: /etc/ssl
✅ DNS: /etc/resolv.conf
✅ 时区: /usr/share/zoneinfo
❌ ~/Projects/FeClaw/           → 不可见
❌ ~/.local/                    → 不可见（非必要）
❌ /etc/sudoers                 → 不可见
❌ /var/run/docker.sock         → 不可见
❌ /root/                       → 不可见
```

沙箱里的代码看不到任何 FeClaw 的代码、数据库、配置、密钥。攻击者无法篡改平台。

### 攻击链对比

```
攻击者拿到 lch shell
    ↓
    ├── sudo 方案
    │   └── sudo ip netns exec feclaw-sandbox bwrap --bind / / -- /bin/bash
    │       └── bwrap 内：root → 写 /etc/sudoers → 永久 root
    │
    └── setuid helper 方案
        └── ./helper bwrap --bind / / -- /bin/bash
            ↓ helper 进入 netns 后 setuid(lch)
            bwrap 内：user ns 里的假 root（映射回 lch）
            └── 写 /etc/sudoers → ❌ Permission denied
               写 ~/Projects/FeClaw/data/feclaw.db → ❌ 文件不在沙箱里
               写 ~/.ssh/authorized_keys → 不在沙箱里
               跑 curl https://api.github.com → ✅ 可以（公网正常）
```

---

## 决策记录

| 时间 | 决策 | 原因 |
|:----|:----|:-----|
| 17:00 | 共享 netns + iptables | 比每任务 netns 简单，安全够用 |
| 17:06 | 用 systemd oneshot 而非 Python init | 后端永远不跑特权 |
| 17:09 | 运行时用 `sudo -n` | 只有 ip netns exec 需要 root |
| 17:14 | `sudoers *` 通配符 | 设计时未充分考虑提权风险 ❌ |
| 18:01 | 发现通配符可提权 root | 你指出的 🔴 致命问题 |
| 18:05 | 提出 AmbientCapabilities | 但 CAP_SYS_ADMIN 太宽 ❌ |
| 18:05 | 提出 setuid helper + privilege drop | 精确控制，最小权限 |
| 20:33 | 加上**文件系统白名单**（你提出的） | bwrap mount ns 天然隔离 home |
