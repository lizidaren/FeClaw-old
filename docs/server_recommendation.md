# 服务器选型建议

## 需要部署的服务

| 服务 | 技术栈 | 默认端口 |
|------|--------|:--------:|
| FeClaw 后端 | Python FastAPI | 8080 |
| FeClaw 前端 | Next.js（Node.js） | 3000 |
| Sandbox Unix socket 监听 | FastAPI 子进程 | Unix socket |
| FUSE 守护（Phase 2） | Python pyfuse3 | 常驻进程 |
| SQLite 数据库 | 文件型，无需单独服务 | — |

## 建议配置

### 最低配置（个人开发/1-2 并发用户）

| 项目 | 规格 | 说明 |
|------|------|------|
| **CPU** | 2 vCPU | 1 核跑后端 + 1 核剩给 sandbox |
| **内存** | 2 GB | 后端 200MB + 缓存 128MB + sandbox 128MB×2 |
| **磁盘** | 20 GB | OS 10G + 缓存 5G + 余量 |
| **带宽** | 5 Mbps | 够用，主要交互是 JSON 和小文件 |
| **系统** | Ubuntu 22.04+ | 比 20.04 内核新，namespace 支持更好 |
| **月费** | ~¥50-80 | |

### 推荐配置（3-5 并发用户/稳定运行）

| 项目 | 规格 | 说明 |
|------|------|------|
| **CPU** | 4 vCPU | 2 核后端 + 2 核并行 sandbox |
| **内存** | 4 GB | 后端 + 缓存 256MB + sandbox 128MB×4 |
| **磁盘** | 40 GB | OS + 磁盘缓存 + 日志 |
| **带宽** | 10 Mbps | COS 读写更快 |
| **系统** | Ubuntu 22.04+ | ❗内核 ≥5.19 才能完全支持 namespace |
| **月费** | ~¥100-150 | |

### 奢侈配置（多用户/生产环境）

如果未来要多用户，可以再加。

## 大厂推荐（从深圳访问的延迟）

| 厂商 | 推荐区域 | 到深圳延迟 | 参考机型 | 月费（4C4G） |
|------|---------|:---------:|---------|:-----------:|
| **腾讯云** ⭐ | 上海/广州 | <10ms | CVM S5.4XLARGE16 | ~¥120 |
| **阿里云** ⭐ | 华南1（深圳） | <5ms | ECS ecs.g7.xlarge | ~¥140 |
| **华为云** | 华南-广州 | <10ms | HECS c6s.xlarge.2 | ~¥100 |
| **UCloud** | 广州 | <8ms | UHost 快杰型 | ~¥90 |
| **AWS 中国** | 北京/宁夏 | ~30ms | EC2 t3.large | ~¥200+（含税贵） |

**重点推荐腾讯云或阿里云**——你有腾讯云 COS，同厂商内网传输免费，延迟最低。

## 为什么建议 Ubuntu 22.04+ 而不是 20.04

现在的环境是 Ubuntu 20.04（内核 6.6 WSL2），但服务器上：

| 特性 | Ubuntu 20.04 (5.4) | Ubuntu 22.04 (5.15) | Ubuntu 24.04 (6.8) |
|------|:------------------:|:-------------------:|:------------------:|
| 内核 | 5.4 | 5.15 | 6.8 |
| `unshare` 完整支持 | ✅ 基本 | ✅ | ✅ 更完善 |
| cgroup v2 | ❌ v1 | ✅ 混合 | ✅ v2 |
| `clone3` | ❌ | ✅ | ✅ |
| `io_uring` | ❌ | ✅ | ✅ 更好 |
| `seccomp` | ✅ 完整 | ✅ 完整 | ✅ 完整 |
| `landlock` | ❌ | ✅ | ✅ 更完善 |

**主要是 `clone3`** —— Python 3.12 的线程实现依赖 `clone3`，20.04 内核老可能不支持，导致 Python 在沙箱里开线程失败。

## 部署清单

```
服务器到手后：
1. apt update && apt upgrade
2. apt install python3 python3-pip python3-venv
3. apt install bubblewrap libfuse3-dev fuse3  # 沙箱 + FUSE
4. git clone FeClaw 到 /opt/feclaw
5. pip install -r requirements.txt
6. 配置 .env（COS 密钥、JWT 密钥等）
7. 配置 systemd 服务（后端 + 前端）
8. sudo apt install nginx（反向代理 + SSL）
9. 配置域名 + Let's Encrypt 证书
```

额外建议：
- **提个 issue 到腾讯云**，问问能不能搞个新用户优惠（深圳中学生开发者，应该能拿到 ¥50/月左右的折扣）
- 可以用腾讯云**轻量应用服务器**（Lighthouse），自带流量包，管理也简单，4C4G 大概 ¥100/月
