# FUSE Agent 隔离修复计划

## 问题

当前 FUSE 守护进程用 `VirtualFileSystem()`（无参）初始化，base_path 为
`feclaw/user_workspaces//`（空 user_id），不同 Agent 的文件混在一起。

## 修复方案

### 改 FUSE 守护进程根为 COS 全视图

不再限制为某个 user/agent 的 base_path，而是展示 `feclaw/` 下的完整 COS 树：

```
/tmp/feclaw-fuse/
├── agents/
│   ├── {agent_hash}/workspace/    ← Agent A1 独享
│   ├── {agent_hash2}/workspace/   ← Agent A2 独享
│   └── ...
├── user_workspaces/
│   └── {user_id}/workspace/
└── public/                         ← 公共共享
```

### sandbox bind mount 精确路径

`_build_bwrap_bash_command()` 从 bind `/tmp/feclaw-fuse` 全量挂载
改为 bind `/tmp/feclaw-fuse/agents/{agent_hash}/workspace` 到 `/workspace`

### 改动文件

| 文件 | 改动 |
|------|------|
| `services/vfs_fuse_daemon.py` | FUSE root base_path 改为空（从 `feclaw/` 开始），ls/cat 等操作适配全 COS 树 |
| `services/sandbox_manager.py` | bind mount 路径改为 `.../agents/{agent_hash}/workspace` |
| `docs/fuse_preview.md` | 更新文档 |

### 验收标准

```bash
# FUSE 挂载后能看到完整结构
ls /tmp/feclaw-fuse/
# 输出: agents/  user_workspaces/  public/

# Agent A1 的 sandbox 里
ls /workspace
# 只看到 A1 自己的文件（feclaw/agents/{hash_A1}/workspace/ 下的内容）

# Agent A2 的 sandbox 里
ls /workspace
# 只看到 A2 自己的文件（feclaw/agents/{hash_A2}/workspace/ 下的内容）
```
