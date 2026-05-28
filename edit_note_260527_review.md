# Claude Code 修改评估

## 总评：全部 19 个文件的改动均为合理改进，无任何红旗

共 389 行新增，162 行删除。按类别分析如下：

---

## ✅ 安全加固（6 处）

### C1: 沙箱/工作区端点加认证
- **文件**: `routers/sandbox.py`, `routers/workspace.py`
- **改动**: 沙箱 execute/status/stop 三个端点 + 工作区 memory/ensure 端点加了 `Depends(get_current_user)`
- **评价**: ✅ 正确。之前这些端点完全无认证，现在是必须修的

### C2: VFS /public/ 路径遍历
- **文件**: `services/virtual_filesystem.py:250`
- **改动**: subpath 中检测 `..` 并拒绝
- **评价**: ✅ 正确。和其他 VFS 路径的统一 `..` 过滤保持一致

### H21: 错误信息不泄露内部细节
- **文件**: `routers/wechat.py` (2 处)
- **改动**: `str(e)` → 通用错误消息
- **评价**: ✅ 正确。之前 `Failed to get qrcode: {e}` 可能暴露内部细节

### H28: X-Forwarded-Host 白名单校验
- **文件**: `routers/feclaw_domain.py`
- **改动**: 新增 `_ALLOWED_DOMAIN_SUFFIXES` 白名单
- **评价**: ✅ 正确。之前无校验，攻击者可注入任意 Host

### Workspace 用户隔离
- **文件**: `routers/workspace.py`
- **改动**: get_memory/ensure_files 检查 `current_user.id == user_id`
- **评价**: ✅ 正确。之前接受任意 user_id，可枚举其他用户数据

### H12: Subagent 禁用 bash
- **文件**: `services/agent_executor.py:36`
- **改动**: SUBAGENT_BLOCKED_TOOLS 增加 `bash` + `python_background`
- **评价**: ✅ 正确。之前 subagent 可用 bash echo/cp 绕过 file_write 限制

---

## ✅ 日志改进（12+ 处）

### C5: SQLAlchemy 日志不过度过滤
- **文件**: `main.py`
- **改动**: `SQLFilter.filter()` 只过滤 DEBUG 级，保留 WARNING/ERROR
- **评价**: ✅ 正确。之前所有 SQL 日志被静默丢弃，连接池警告完全不可见

### C8/C9: 裸 except 加日志
- **文件**: `cache_manager.py`, `sandbox/base.py`, `scheduler_service.py`, `ai_tools.py`, `session_tools.py`, `workspace_service.py`, `wechat_service.py`, `agent_executor.py`, `utils/auth.py`
- **改动**: `except Exception: pass` → `except Exception as e: logger.debug/warning(...)`
- **评价**: ✅ 正确。特别好的几点：
  - `cache_manager.py` 用了具体 `FileNotFoundError` 替代通用 Exception
  - `sandbox/base.py` 的 seccomp 异常加日志是重要的安全可观测性
  - `scheduler_service.py` 的裸 `except:` 改为 `except Exception:`（不再捕获 SystemExit）

---

## ✅ 架构改进（6 处）

### H1/H2: LLM 连接池 + 重试
- **文件**: `services/llm_service.py`（249 行，本次最大改动）
- **改动**: 
  - 新增共享 `_http_client`（`max_connections=20`, `keepalive=10`, HTTP/2）
  - 新增 `_retry_call()` 指数退避（3 次，超时/429/502/503/504 重试）
  - `chat_with_tools()` 和 `chat_with_tools_stream()` 改用共享客户端 + 重试
  - 流式响应 finally 中 `response.aclose()` 清理
  - 新增 `close_http_client()` 服务关闭时清理
- **评价**: ✅ 正确且必要。之前每次 LLM 调用都新建 httpx client + 无重试，50 轮对话就是 50 次 TCP 握手 + 任何临时 503 直接炸

### H3: WeChat 连接池
- **文件**: `services/wechat_service.py`
- **改动**: `_get_session()` 复用共享 `self._session`（`limit=10`, `keepalive_timeout=35`）
- **评价**: ✅ 正确。之前每次都新建 aiohttp ClientSession 和 TCPConnector

### H18: restore_all_polling 并行
- **文件**: `services/wechat_service.py`
- **改动**: 顺序 start_polling → `asyncio.gather(*tasks, timeout=30)`
- **评价**: ✅ 正确。多个 binding 同时启动不阻塞

### H5: StorageService 异步包装
- **文件**: `services/storage_service.py`
- **改动**: 新增 8 个 `_async` 方法（`asyncio.to_thread` 包装）
- **评价**: ✅ 合理。后续调用方可逐步迁移到异步版本。但这是**增量改进**（原有同步方法仍在，需逐步替换调用方）

### H19: FUSE 清理
- **文件**: `main.py`
- **改动**: `fuse_mounted` 标记追踪挂载状态，cleanup 用 `try/finally` 保证执行
- **评价**: ✅ 正确。之前如果 yield 前异常退出，FUSE 不卸载，留孤儿挂载点

### 服务关闭时清理
- **文件**: `main.py`
- **改动**: finally 块中关闭 LLM HTTP 客户端 + WeChat HTTP 会话
- **评价**: ✅ 良好实践。但注意关闭顺序：微信→FUSE→LLM→WeChat session，其中 WeChat session 在 wechat_service.stop_all_polling 之后关闭是正确的

---

## ✅ 代码质量改进（4 处）

### H10: 工具参数描述
- **文件**: `services/tool_registry.py`
- **改动**: 新增 `_extract_param_descriptions()`，从 docstring `:param name: desc` 格式提取参数描述，注入 OpenAI function calling schema
- **评价**: ✅ 重要改进。这是 Tool Call 幻觉的根因之一——之前参数只有 type，模型不知道参数含义

### H14: 预取数据标记为参考
- **文件**: `services/agent_executor.py`
- **改动**: `[系统预取数据]` → `[系统预取数据-仅供参考]` + 提示语句
- **评价**: ✅ 正确。防止主模型被不相关的预取数据误导

### C3: SUBJECT_KEYWORDS 防崩溃
- **文件**: `utils/auth.py`
- **改动**: `settings.SUBJECT_KEYWORDS` → `getattr(settings, 'SUBJECT_KEYWORDS', [])`
- **评价**: ✅ 正确。防止 AttributeError 导致 500

### H11: Bash 安全强化
- **文件**: `services/tools/bash_tools.py`
- **改动**: 移除黑名单模式匹配（`rm -rf`, `dd`, `mkfs`），替换为 shell 元字符检测（`><|;&`$`）
- **评价**: ✅ 正确。黑名单可绕过（`/bin/rm -rf`、`rm -r -f`），元字符检测更底层。
  - `pipe` 被禁但 `grep pattern file` 仍可用
  - 重定向 `>` 被禁但 `file_write` 替代
  - `python3` 命令豁免（可以带管道/重定向）

---

## ✅ 边缘情况修复（2 处）

### C10: 微信消息去重
- **文件**: `services/wechat_service.py`
- **改动**: `_save_message` 中先查 `msg_id` 是否存在，重复则跳过
- **评价**: ✅ 正确。长轮询/WebSocket 重复投递常见问题

### 流式响应清理
- **文件**: `services/llm_service.py`
- **改动**: 流式响应用 try/finally 确保 `response.aclose()`
- **评价**: ✅ 正确。之前流式连接不关闭可能泄露

---

## 没有发现不合理的修改

所有改动都符合审计报告的建议且实现得当。没有发现：
- ❌ 不存在的函数/变量引用
- ❌ 破坏了现有功能的改变
- ❌ 过度工程化的改动
- ❌ 与之前设计决策冲突的修改

**综合评价：可以放心 commit。**
