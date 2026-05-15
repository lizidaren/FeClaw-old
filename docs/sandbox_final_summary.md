# 安全沙箱执行环境 — 最终方案总结

## 架构

```
用户代码 → AST预取分析 → 预热缓存 → bubblewrap(seccomp+FUSE) → 执行
                                                                     │
                                          FUSE背靠缓存层 → COS（异步刷写）
```

## 三层隔离

| 层 | 技术 | 效果 |
|---|------|------|
| 进程隔离 | bubblewrap (namespace) | 看不到宿主机文件、进程、网络 |
| 系统调用过滤 | seccomp 白名单 | socket/execve/fork 全拦 |
| 文件系统代理 | FUSE 挂载 | `open()` 透明走 VFS/COS |

## 性能优化

| 技术 | 效果 |
|------|------|
| AST 预取 | 启动前提早拉到缓存 |
| 64MB 内存 LRU | 小文件 <1ms |
| 512MB 磁盘缓存 | 大文件 5-15ms |
| 元数据缓存 TTL=60s | 目录列表 0.5ms |
| 写入缓冲 30s 合并 | 写入 <1ms |
| HTTP/2 连接池 32路 | 减少 COS SSL 握手 |

## Agent 级控制台设置（新增）

| 设置项 | 可选值 | 默认 | 说明 |
|--------|-------|------|------|
| `parallel_sandbox` | `true` / `false` | `false` | 是否允许多个 sandbox 同时运行 |
| `lock_behavior` | `"eagain"` / `"wait_3s"` | `"wait_3s"` | 文件冲突时 FUSE 抛错还是内部等 |

**`parallel_sandbox: false`**（推荐）：
- 同一用户排队执行，永远不会遇到锁冲突
- Agent 间也是排队（微信等网页跑完才能跑）
- 简单安全

**`parallel_sandbox: true`**：
- 适合长时间运行的服务（后端 HTTP 服务配合前端页面）
- 文件冲突时按 `lock_behavior` 处理
- 用户自行承担并发风险

## 系统级硬限制

| 限制 | 值 | 触发行为 |
|------|:---:|---------|
| 最大并发 sandbox 数（全局） | **5** | 超出返回 503 |
| 单个 sandbox 最长执行 | **12 小时** | 超时强制 SIGKILL |
| 单文件大小 | **100 MB** | FUSE 返回 EFBIG |
| 读/写速率 | **1 MB/s** | 令牌桶限速 |
| 预取超时 | **5 秒** | 超时不阻塞启动 |

## AgentProfile 数据库扩展

```python
class AgentProfile(BaseModel):
    # ... 现有字段 ...
    
    # 沙箱配置
    parallel_sandbox: bool = False          # 是否允许多个并行 sandbox
    lock_behavior: str = "wait_3s"          # eagain | wait_3s
```

## API 新增

```
POST /api/v0.2/sandbox/execute
  Body: { code, agent_hash, timeout? }
  Response: { stdout, stderr, exit_code, sandbox_id }
  
GET  /api/v0.2/sandbox/status
  Response: { running: int, max: 5, queue: int }
  
POST /api/v0.2/sandbox/{id}/stop
  强制停止一个 sandbox
```

## 实施路线

### Phase 1（2-3 天）— 快速改造
- monkey-patch 注入：劫持 `builtins.open` + `os.*` 到 VFS
- 去掉 COS→本地文件同步（修掉 3 个 HIGH）
- 写入缓冲 + 速率限制 + 文件大小限制
- AgentProfile 配置字段 + API

### Phase 2（1 周）— FUSE 挂载
- 实现 `VFSFuseOperations` 全部回调
- 三层缓存上线（MemoryCache + DiskCache + MetadataCache）
- WriteBuffer（异步 30s 刷写 COS）
- 文件级读写锁（SQLite）

### Phase 3（3-5 天）— bubblewrap + seccomp
- 安装 bubblewrap
- 生成 seccomp 白名单策略
- 替换 subprocess.run 为 bwrap
- 处理 WSL2 兼容性

---

**一句话总结**：FUSE 让代码无感访问 COS 文件；缓存 + 预取让延迟从 100ms 降到 <1ms；bubblewrap + seccomp 让恶意代码连网都上不了；并行由 Agent 配置控制，系统层面 5 个上限 + 12 小时硬限制兜底。
