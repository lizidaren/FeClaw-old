# Agent 删除清理功能

## 概述

Agent 删除功能现在支持完整的资源清理，确保删除 Agent 时不会留下孤立数据。

## 功能特性

### 1. 数据库记录清理

删除以下与 Agent 相关的数据库表记录：

| 表名 | 说明 |
|------|------|
| `wechat_binding` | 微信绑定关系 |
| `wechat_messages` | 微信消息记录（通过 binding_id 关联删除） |
| `file_permissions` | 文件权限记录 |
| `agent_config` | Agent 配置 |
| `agent_usage_log` | Agent 使用日志 |
| `conversation_sessions` | 对话会话 |
| `scheduled_tasks` | 定时任务 |
| `share_mappings` | 分享链接映射 |
| `chat_history` | 聊天历史 |

### 2. VFS 存储数据清理

删除腾讯云 COS 上的 VFS 数据：

- 路径前缀：`feclaw/agents/{agent_hash}/`
- 包括：workspace、public、memory 等目录下的所有文件

### 3. 本地配置文件清理

删除 `agent_profiles/{agent_hash}/` 目录下的所有文件：

- `persona.md` - Agent 人设
- `tools.json` - 工具配置
- `config.json` - Agent 配置

## API 端点

### DELETE `/api/console/agents/{agent_id}`

删除指定的 Agent 及其所有关联资源。

**权限要求**：用户只能删除自己创建的 Agent

**请求示例**：
```bash
curl -X DELETE http://localhost:8082/api/console/agents/1 \
  -H "Authorization: Bearer <token>"
```

**响应示例**：
```json
{
  "status": "success",
  "message": "Agent deleted successfully",
  "agent_hash": "5178",
  "cleanup_summary": {
    "database_records": {
      "wechat_bindings": 0,
      "wechat_messages": 0,
      "file_permissions": 0,
      "agent_configs": 2,
      "agent_usage_logs": 100,
      "conversation_sessions": 5,
      "scheduled_tasks": 1,
      "share_mappings": 0,
      "chat_history": 50
    },
    "vfs_files_deleted": 15,
    "local_files_deleted": 3,
    "errors": []
  }
}
```

## 事务处理

删除操作使用数据库事务确保数据一致性：

1. 清理数据库记录（在一个事务中）
2. 清理 VFS 存储（COS）
3. 清理本地文件
4. 删除 Agent 记录本身
5. 提交事务

如果任何步骤失败，整个事务会回滚，确保不会出现部分删除的情况。

## 错误处理

- 如果 COS 配置不完整，VFS 清理会被跳过（记录警告日志）
- 如果本地文件删除失败，会记录错误但不影响其他清理操作
- 数据库操作失败会触发完整的事务回滚

## 测试

运行测试脚本验证功能：

```bash
python3 test_agent_cleanup.py
```

测试覆盖：
- ✅ 数据库记录清理
- ✅ 本地配置文件清理
- ✅ Agent 记录删除
- ✅ 事务回滚保护

## 实现文件

- `services/agent_cleanup_service.py` - 清理服务实现
- `routers/console.py` - API 端点（delete_agent 函数）
- `test_agent_cleanup.py` - 测试脚本

## 注意事项

1. **不可逆操作**：删除 Agent 是不可逆的，所有数据将被永久删除
2. **权限验证**：只有 Agent 所属用户才能执行删除
3. **COS 依赖**：如果腾讯云 COS 未配置，VFS 清理会被跳过
4. **日志记录**：所有删除操作都会记录详细日志，便于审计和问题排查
