# 沙箱执行：完整调用时间线

> 以 App 系统的 code 端点 `POST /apps/vocab-app/api/word-list` 为例

---

## 概要

```
用户请求                          Netns/网络           UID
   ↓                             宿主机 netns         lch
apps_gateway._route_request()
   ↓                             宿主机 netns         lch
handle_code()
   ↓                             宿主机 netns         lch
SandboxManager.exec_code()
   ↓                             宿主机 netns         lch
helper (setuid root)! → setns! → feclaw-sandbox!     ROOT（~1ms）
                           ↓      feclaw-sandbox      lch（已丢权）
                   bwrap --unshare-all
                           ↓      新 netns (空)       假 root→lch
                   seccomp + mount ns
                           ↓      新 netns + 白名单   假 root→lch
                   用户代码
                           ↓
                   结果返回
```

---

## 逐帧时间线

### 第 0 步：开机（root，一次性）

```
systemd oneshot (feclaw-netns.service)
  UID=root
  └── init_sandbox_netns.sh
        ├── ip netns add feclaw-sandbox          # 创建 netns
        ├── ip link add fl-host ↔ fl-sbx         # 创建虚拟网线
        ├── ip 配 IP 10.200.0.1/10.200.0.2       # 两端地址
        ├── iptables -N FECLAW-SBX-FWD           # 创建自定义链
        ├── iptables -A INPUT -i fl-host -j DROP # 阻止沙箱→宿主机
        ├── iptables DROP 私网段, ACCEPT 公网     # 横向移动防御
        ├── sysctl disable_ipv6                  # 防 IPv6 绕过
        ├── echo 8.8.8.8 > /etc/netns/.../resolv.conf # DNS
        └── 退出 (RemainAfterExit=yes)
  UID=root → 退出
```

**结果**：`feclaw-sandbox` netns 存在，内有 `fl-sbx`（10.200.0.2）、`lo`（已 up）、默认路由（via 10.200.0.1）、DNS 配置、IPv6 禁用。宿主机的 `fl-host` 端挂着 iptables 规则。

---

### 第 1 步：用户请求（lch，宿主机 netns）

```
用户 POST /apps/vocab-app/api/word-list {"page":1}
  ↓
FastAPI 路由 → apps_gateway.py
  UID=lch,  netns=宿主机,  ~/Projects/FeClaw/ 可读写
  ├── 校验 app_id / rate limit
  └── 识别 route_type="code"
```

**此时**：进程在宿主机 netns 中，有完整的文件系统权限。这是后端代码本身的执行环境。

---

### 第 2 步：读取脚本并构建（lch，宿主机 netns）

```
handle_code()
  UID=lch,  netns=宿主机
  ├── vfs.cat("/workspace/apps/vocab-app/list_words.py")
  │     → 从 VFS 读取用户脚本
  │        （COS 或 FUSE，不走本地磁盘）
  ├── SandboxManager(vfs, user_id)
  │     → 初始化解码器、缓存、速率限制器
  └── sandbox.exec_code(code)
        → 已读取的 Python 字符串
```

**注意**：此时代码还是字符串，尚未执行。

---

### 第 3 步：调用 helper（关键特权提升点）

```
exec_code() → _execute_with_bwrap()
  UID=lch
  └── 准备沙箱：
        ├── 写入 /tmp/sandbox_exec_{id}.py   # 临时脚本文件（lch 权限）
        ├── 检查 netns 是否可用
        │     ├── ✅ NetworkIsolationManager.check()
        │     └── → feclaw-sandbox 存在
        └── 拼接命令行：
              /usr/local/libexec/feclaw/helper \      ← ⭐ 核心
                bwrap                                    ← 参数原样传递
                --dev /dev --proc /proc --tmpfs /tmp
                --ro-bind /usr /usr
                --ro-bind /bin /bin
                --ro-bind /lib /lib
                ...
                /usr/bin/python3 /tmp/sandbox_exec_xxx.py
```

`helper` 是唯一使用 setuid 的入口。执行流程：

```
[lch] exec helper
  ↓
┌─ setuid EID 切换 ─────────────────────────┐
│ UID=lch,  EUID=root  ← 因为 chmod u+s     │
│ (整个系统里只有这个二进制是 setuid root)    │
└────────────────────────────────────────────┘
  ↓
1. open("/var/run/netns/feclaw-sandbox")     ← 打开 netns fd
   setns(fd, CLONE_NEWNET)                   ← 进入 feclaw-sandbox
   close(fd)
   ↓
2. ⭐ privilege drop：
   setuid(getuid())     → EUID=lch           ← 丢弃 root！
   setgid(getgid())
   ↓
3. prctl(NO_NEW_PRIVS)                      ← 锁死，子孙进程都无法提权
   ↓
4. exec("/usr/bin/bwrap", argv)             ← 现在以 lch 运行 bwrap
   ↓
┌─ setuid EID 恢复 ─────────────────────────┐
│ EUID=lch（exec 后 kernel 自动从 RUID 继承） │
│ helper 进程被替换为 bwrap，不复存在         │
└────────────────────────────────────────────┘
```

**关键时序**（全部在同一个进程中发生）：

```
time
 │  helper main()
 ├── setns(CLONE_NEWNET)    ← ROOT (~0.01ms)
 ├── setuid(lch)             ← 丢权 (~0.001ms)
 ├── prctl(NO_NEW_PRIVS)    ← 锁死 (~0.001ms)
 ├── exec("bwrap", argv)    ← 替换进程镜像
 │
 │  从这时起 EUID=lch 直到永远
 │  bwrap 没有 setuid，它的子进程也不可能拿回 root
 │
 ├── bwrap unshare(CLONE_NEWNS+CLONE_NEWPID+...)  ← lch
 ├── bwrap seccomp(SCMP_ACT_KILL)                  ← lch
 ├── exec("python3", script)                       ← lch
 │
 └── 用户代码执行完毕
     ↓
     结果写回 stdout → SandboxManager 读取
```

**root 窗口期**：~0.012ms。只够做一件事：进入 feclaw-sandbox。多一行代码的权限都没有。

---

### 第 4 步：bwrap 隔离（lch，新 mount+pid+user ns）

```
bwrap
  UID=lch,  netns=feclaw-sandbox
  ↓
  ├── unshare(CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWIPC | CLONE_NEWCGROUP)
  │     — 创建 mount namespace（系统文件不可见）
  │     — 创建 pid namespace（看不到宿主机进程）
  │
  ├── 配置 mount：
  │     --ro-bind /usr /usr              只读系统二进制
  │     --ro-bind /bin /bin              只读核心命令
  │     --ro-bind /lib /lib              只读库
  │     --ro-bind /etc/ssl /etc/ssl      HTTPS 证书
  │     --tmpfs /tmp                     临时文件
  │     --proc /proc                     虚拟 proc
  │     — 没有 ~/Projects/FeClaw/
  │     — 没有 /etc/sudoers
  │
  ├── 进入 user namespace（"假 root"）：
  │     uid_map: 0 → lch:1     ← 内部看自己是 root
  │     gid_map: 0 → lch:1      但外部看是 lch
  │     ⇒ 写 /etc/sudoers → kernel 检查 my EUID→lch→拒绝
  │     ⇒ 写 ~/Projects/FeClaw/ → 文件在容器里不存在
  │
  ├── 应用 seccomp BPF：
  │     SCMP_ACT_KILL 对：execve（非白名单）、ptrace、bpf、...
  │
  └── exec python3 /tmp/sandbox_exec_xxx.py
```

---

### 第 5 步：用户代码执行（lch，受限）

```
python3
  UID=lch（容器内看起来是 0），netns=feclaw-sandbox
  iptables: 私网 DROP, 公网 ACCEPT
  文件系统: 只有 /usr /bin /lib /etc/ssl /tmp
  
  import socket
  s.connect(('10.200.0.1', 8080))  → INPUT DROP → 超时
  s.connect(('192.168.1.1', 80))   → FORWARD DROP → 超时
  urllib.request.urlopen('https://api.github.com') → MASQUERADE → 200 OK
  
  os.write("/etc/sudoers") → 文件不存在（mount ns 隔离）
  os.write("~/Projects/FeClaw/...") → 文件不存在（mount ns 隔离）
```

---

### 第 6 步：结果返回

```
python3 输出 JSON
  ↓
bwrap 收集 stdout
  ↓
SandboxManager exec_code() 返回 ExecResult
  ↓
handle_code() 解析 JSON → return
  ↓
FastAPI JSONResponse → 用户收到响应
```

---

## 攻击面时间线总结

```
────── 权限变化 ──────    ── netns ──    ── 可访问文件 ──
lch                     宿主机          ~/Projects/FeClaw
  │                                     /etc/sudoers
  │                                     /root/.ssh
  │
helper (setuid root)    ── 0.012ms ──  全部（root 权限）
  │ 只做 setns
  │
  ↓ setuid(lch)
  │
lch                      feclaw-sandbox  只有 /usr /bin /lib
  │                                      /etc/ssl
  │                                      /tmp
  │                                     没有 FeClaw 目录
  │                                     没有 /etc/sudoers
  │                                     没有 ~/.ssh
  │
  ↓
bwrap                   新 netns（空）   只有白名单
  │ 继承 feclaw-sandbox                  没有 home
  │ veth (10.200.0.2)                   没有 system 文件
  │
python3                 同上             同上
```

| 攻击者位置 | 能访问 FeClaw 代码/DB？ | 能写 sudoers？ | 能扫描内网？ |
|:----------|:----------------------|:--------------|:------------|
| 宿主机 lch shell | ✅ 完整访问 | ✅ 需 sudo 密码 | ✅ 可达 |
| helper setuid 窗口期（0.012ms） | ✅ 理论上 | ✅ 理论上，但时间不够做任何事 | ⚠️ 理论上 |
| **bwrap 内部** | **❌ 不可见** | **❌ 文件不存在** | **❌ iptables DROP** |
