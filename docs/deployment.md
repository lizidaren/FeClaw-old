# FeClaw 沙箱网络隔离 — 部署配置

> 参考设计文档: `docs/sandbox_network_isolation.md`

## 前置条件

- Linux 内核支持 network namespaces (`CONFIG_NET_NS=y`)
- `iptables` 已安装
- `bwrap` (bubblewrap) 已安装
- WSL2 可用（WSL1 不支持 netns，将自动回退到 `--share-net`）

## 部署步骤

### 1. 安装初始化脚本

```bash
sudo cp scripts/init_sandbox_netns.sh /usr/local/libexec/init-sandbox-netns.sh
sudo cp scripts/cleanup_sandbox_netns.sh /usr/local/libexec/cleanup-sandbox-netns.sh
sudo chmod +x /usr/local/libexec/init-sandbox-netns.sh
sudo chmod +x /usr/local/libexec/cleanup-sandbox-netns.sh
```

### 2. 配置 systemd oneshot 服务

创建 `/etc/systemd/system/feclaw-netns.service`：

```ini
[Unit]
Description=FeClaw sandbox network namespace setup
Before=feclaw-backend.service
After=network.target

[Service]
Type=oneshot
ExecStart=/usr/local/libexec/init-sandbox-netns.sh
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
```

启用并启动：

```bash
sudo systemctl daemon-reload
sudo systemctl enable feclaw-netns.service
sudo systemctl start feclaw-netns.service
sudo systemctl status feclaw-netns.service
```

### 3. 配置 sudoers

创建 `/etc/sudoers.d/feclaw-sandbox`：

```
# /etc/sudoers.d/feclaw-sandbox
# 仅允许后端以 root 执行 ip netns exec feclaw-sandbox bwrap ...
# 运行时清理脚本
lch ALL=(root) NOPASSWD: /usr/bin/ip netns exec feclaw-sandbox /usr/bin/bwrap *
lch ALL=(root) NOPASSWD: /usr/bin/bash /usr/local/libexec/cleanup-sandbox-netns.sh
```

验证 sudoers 语法：

```bash
sudo visudo -c -f /etc/sudoers.d/feclaw-sandbox
```

### 4. 验证部署

```bash
# 检查 netns 是否存在
ip netns list | grep feclaw-sandbox

# 检查 veth 是否创建
ip link show fl-host

# 从 sandbox netns 内验证网络
sudo ip netns exec feclaw-sandbox ping -c 1 8.8.8.8

# 验证隔离：localhost 应被阻止
sudo ip netns exec feclaw-sandbox curl -m 3 http://127.0.0.1:8080 2>&1
# 预期：连接超时或被拒绝

# 验证隔离：内网地址应被阻止
sudo ip netns exec feclaw-sandbox curl -m 3 http://192.168.1.1 2>&1
# 预期：连接超时或被拒绝
```

## 回退

如果网络隔离导致问题，可以安全禁用：

```bash
# 停止并禁用 systemd 服务
sudo systemctl stop feclaw-netns.service
sudo systemctl disable feclaw-netns.service

# 清理 netns 和 iptables 规则
sudo /usr/local/libexec/cleanup-sandbox-netns.sh
```

后端代码会自动检测 netns 不可用，回退到原有的 `--share-net` 行为，无需修改代码或重启。
