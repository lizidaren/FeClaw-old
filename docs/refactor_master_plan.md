# FeClaw 系统重构总体规划

> 2026-05-16 制定
> 涉及 FUSE、Config、定时任务、Heartbeat 四大模块

---

## 一、已完成（已提交）

| # | 事项 | Commit |
|:-:|:-----|:-------|
| 1 | FUSE Phase 2A-2C：完整 FUSE 守护进程 + 条件沙箱 + 真实 bash | `8d60c51` ~ `1c4e74a` |
| 2 | FUSE public 写保护 + 模块级回退保护 | `0355e8a`, `5450178` |
| 3 | FUSE /config/ 虚拟配置读写 | `6bb133c` |
| 4 | Config 系统重构：agent_hash 联合唯一 + permission 权限列 | `e6c1b38` |
| 5 | Per-sandbox FUSE 实例（_ensure_sandbox_fuse 懒加载） | `e6c1b38` |

---

## 二、待实现（按优先级排列）

### Phase A：定时任务体系重构 🥇

#### A1. HeartbeatService → SchtasksService（平台级定时任务）
- 重命名文件：`services/heartbeat_service.py` → `services/schtasks_service.py`
- 重命名类：`HeartbeatService` → `SchtasksService`
- DEFAULT_TASKS 精简：
  ```
  移除: sync_memory（归到 Agent 级）
  保留: health_check, cleanup
  新增: cleanup_stale_sandbox_fuses（僵尸 FUSE 回收）
  ```
- `main.py` 引用更新

#### A2. 新增 AgentTimerService（Agent 级独立定时器）
- 新增 `services/agent_timer_service.py`
- 每个 Agent 独立 APScheduler CronTrigger
- 任务：`sync_memory`（per-Agent 记忆提炼）
- 间隔可配（通过 `/config/` 系统）
- 生命周期：Agent 初始化时启动，空闲超时后停止

#### A3. ScheduledTask 模型扩展
```python
# models/database.py — ScheduledTask 新增字段
output_mode: str          # "session" | "push" | "file"
session_mode: str         # "current" | "new"  
pre_generate: str         # "none" | "1min" | "3min"
source_session_id: str    # output=session 时记录
file_path: str            # output=file 时记录
channel: str              # 创建时自动记录当前渠道
```

#### A4. 新增 `create_cron_job` 工具
- 唯一的 cron 工具，替代 `schedule_reminder`
- 参数：

| 参数 | 类型 | 默认值 | 说明 |
|:-----|:----:|:------:|:-----|
| `prompt` | str | 必填 | 到时间执行的提示词 |
| `schedule` | str | 必填 | 单次: "YYYY-MM-DD HH:MM" / "in N minutes" / "HH:MM"<br>循环: cron 表达式 "分 时 日 月 周" |
| `output` | enum | `"session"` | 执行结果去哪：session / push / file |
| `session_mode` | enum | `"new"` | 在哪执行：current / new |
| `pre_generate` | enum | `"none"` | 预生成：none / 1min / 3min |
| `file_path` | str | None | output=file 时必填 |

#### A5. 执行逻辑（scheduler_service.py 适配）

根据 `output` 和 `session_mode` 分支：

```
output=session + session_mode=current
  将 prompt 注入到 source_session_id 的对话中
  Agent 在上下文中看到 prompt → 回复 → 用户可见
  
output=session + session_mode=new
  开临时新 session
  注入 prompt（无历史上下文）
  Agent 执行 → 回复 → 发到 source_session 对应的 channel
  session 保留（用户可查看）
  
output=push + session_mode=new
  ⚠️ 仅限当前 session 所在渠道（不允许跨渠道推送）
  例如：当前在飞书 → 结果推飞书；在 Web → 结果推 Web
  开临时新 session → 执行 → 结果推渠道消息

output=file + session_mode=new
  开临时新 session → 执行 → 结果写入 VFS file_path
  不通知用户
```

**渠道限制规则**：
```
创建时的渠道     →  output=push 只能推到同一渠道
飞书群创建的     →  只能推飞书
Web 创建的      →  只能推 Web
不跨渠道推送     →  安全考虑，现阶段不允许
```

#### A6. ScheduledTask → 添加 cron 支持
现有 `schedule_cron_task()` 已实现（CronTrigger），但 Agent 没有入口调用。  
`create_cron_job` 填 `schedule="0 8 * * *"` → 内部调 `schedule_cron_task()` 或 `schedule_task_raw()`。

#### A7. pre_generate 执行逻辑
```
pre_generate=none   → 到时间直接执行
pre_generate=1min   → scheduled_at - 1min 预生成（LLM 提前跑一次）
                         → scheduled_at 直接用预生成结果（不卡 LLM）
pre_generate=3min   → scheduled_at - 3min 预生成
```

对 `output=file` 或 `session_mode=new` 的 task 类型也生效。

---

### Phase B：FUSE 僵尸回收 🥈

#### B1. Sandbox FUSE 注册表
- `services/vfs_fuse_daemon.py` 新增模块级 `_SANDBOX_FUSE_REGISTRY`
- `register_sandbox_fuse()` / `touch_sandbox_fuse()` / `cleanup_stale_fuses()`

#### B2. heartbeat（现 Schtasks）接入
- `schtasks_service.py` DEFAULT_TASKS 新增：
  ```python
  {"name": "cleanup_stale_sandbox_fuses", "description": "清理30分钟未活跃的 FUSE 实例"}
  ```
- 超时时间默认 1800s（30分钟），后期可通过 config 配置

---

### Phase C：清理与收尾 🥉

#### C1. `_cleanup_sandbox_fuse()` 补上
在 `sandbox_manager.py` 的 `exec_code()` finally 块中调用 cleanup。
配合 A2 的 AgentTimer：sandbox 结束时标记，timer 超时后真正清理。

#### C2. 已废弃的 `user_workspaces/` 路径
- 新 Agent 初始化直接写入 `feclaw/agents/{hash}/agent/{soul,identity,user,memory}.md`
- 旧数据不动，标记 deprecated

#### C3. 全局 FUSE `/config/` 写保护
- 全局 FUSE 的 `/config/` 设为只读（`permission=read`）
- `echo > /config/xxx` → EACCES
- 写配置只能走 sandbox 专属 FUSE（有 agent_hash 上下文）

#### C4. `stress_test.py` 入库

---

## 三、文件变更总览

| 文件 | Phase | 操作 |
|------|:-----:|:----:|
| `services/heartbeat_service.py` | A1 | 重命名为 schtasks_service.py |
| `services/schtasks_service.py` | A1 | 改名后精简任务列表 |
| `services/agent_timer_service.py` | A2 | **新增** |
| `models/database.py` | A3 | ScheduledTask 加 6 个字段 |
| `services/agent_tools_service.py` | A4 | 新增 create_cron_job，移除 schedule_reminder |
| `services/scheduler_service.py` | A5, A6, A7 | 适配新参数，Pre-generate 支持 task |
| `services/vfs_fuse_daemon.py` | B1 | 注册表 + cleanup 函数 |
| `services/sandbox_manager.py` | C1 | finally 块调 cleanup |
| `main.py` | A1, B | 改名引用 + 初始化 |
| `tests/stress_test.py` | C4 | 入库 |

---

## 四、优先级建议

```
Phase A ████████████████████░░░░  (核心，立即开始)
Phase B ████████████░░░░░░░░░░░░  (与 A 关联，一起做)
Phase C ██████░░░░░░░░░░░░░░░░░░  (收尾，可延后)
```

### C5. Agent 初始化时预填默认配置

**问题**：`DEFAULT_CONFIG` 里的配置项是代码硬编码的，只在 `get_config()` 找不到 DB 记录时回退。
但 `set_config()` 需要先写入才能生效，且 FUSE 读 `/config/xxx` 时**不会回退到 DEFAULT_CONFIG**，
只在 AgentConfig 表中查询。所以默认配置实际上无法通过 FUSE 读到。

**修复**：在 `agent_init_service.py` 中，Agent 初始化时遍历 `DEFAULT_CONFIG`，
将每个配置项写入 `AgentConfig` 表：

```python
def initialize_agent(self, db, agent):
    # 现有初始化逻辑...
    
    # 预填默认配置
    from services.agent_tools_service import DEFAULT_CONFIG
    for key, value in DEFAULT_CONFIG.items():
        config_key = f"config.global.{key}"
        existing = db.query(AgentConfig).filter(
            AgentConfig.key == config_key,
            AgentConfig.agent_hash == agent.hash,
        ).first()
        if not existing:
            db.add(AgentConfig(
                key=config_key,
                value=str(value),
                agent_hash=agent.hash,
                permission="readwrite",
                description=f"默认配置: {key}",
            ))
```

这样新初始化的 Agent 就能通过 FUSE `cat /config/config.global.heartbeat.interval` 看到默认值了。

### C6. Config 路径扁平化

**问题**：当前配置 key 有两种格式（VFS 扁平 key 和 ATS 前缀 key），且 channel 通过 DB 字段表达，
不直观、易混淆。

**方案**：路径即身份，用 FUSE 路径结构直接表达配置的 scope。

```
新 FUSE 路径结构：
/config/global/{key}              →  全局配置
/config/channels/{name}/{key}     →  渠道配置（name: feishu/wechat/web）
/config/agents/{hash}/{key}       →  Agent 级配置（per-sandbox FUSE 使用）
```

AgentConfig 表去掉 `channel` 字段（冗余），key 直接从 `/config/` 之后开始：

```python
# DBC key 示例
"global/streaming"                          # 全局
"channels/feishu/streaming"                 # 飞书渠道
"channels/wechat/api_key"                   # 微信渠道
"agents/5178/memory_sync.interval"          # Agent 级
```

**好处**：
1. 所见即所得 —— cat /config/channels/feishu/streaming 就是飞书渠道的 streaming 配置
2. 不需要隐晦的 channel 字段
3. FUSE 路径直接映射 DB key，不需要做前缀转换
4. ATS 的 get_config/set_config 和 VFS 的 /config/ 路径统一成一套逻辑

**待实现范围**：
- models/database.py: AgentConfig 去掉 channel 字段（或标记 deprecated）
- services/agent_tools_service.py: get_config/set_config/list_configs 重写
- services/virtual_filesystem.py: _read/_write/_list/_ls_config 适配新路径
- services/vfs_fuse_daemon.py: /config/ 路径处理适配
- 数据迁移：现有 config.global.xxx → global/xxx, config.feishu.xxx → channels/feishu/xxx

### C6（修正版）: Config 路径扁平化 + 目录结构落地

**设计原则**：路径即身份。sandbox 专属 FUSE 已经知道 agent_hash，路径中不重复。

**FUSE 中看到的 /config/ 目录结构**：
```
/config/
├── persona                        # Agent 级（隐式 scope 到当前 agent_hash）
├── tools                          # Agent 级
├── memory_sync.interval           # Agent 级
├── config                         # Agent 级（合并配置 JSON）
│
├── global/                        # 全局（agent_hash=NULL）
│   ├── streaming
│   ├── show_tool_calls
│   ├── heartbeat.interval
│   ├── session.auto_load
│   ├── session.summary_trigger_count
│   └── deep_thinking
│
├── channels/                      # 渠道（通过路径分段表示，不再用 channel 字段）
│   ├── feishu/
│   │   └── streaming
│   ├── wechat/
│   │   └── streaming
│   └── web/
│       └── streaming
│
├── tasks/
│   ├── default.output
│   ├── default.session_mode
│   └── default.pre_generate
│
└── platform/                      # 系统级，Agent 只读
    ├── fuse.timeout
    ├── cleanup.interval
    └── health_check.interval
```

**DB key 映射**：
```
FUSE 路径                          DB key
───────────────────────────────    ─────────────────
/config/persona                    agents/{hash}/persona
/config/global/streaming           global/streaming
/config/channels/feishu/streaming  channels/feishu/streaming
/config/tasks/default.output       tasks/default.output
/config/platform/fuse.timeout      platform/fuse.timeout
```

**改动范围**：
1. models/database.py: AgentConfig `channel` 字段标记 deprecated
2. services/agent_tools_service.py: get_config/set_config 完全重写（路径即 key）
3. services/virtual_filesystem.py: _read/_write/_list_config 适配
4. services/vfs_fuse_daemon.py: /config/ 路径硬编码目录树 + 读写适配
5. 数据迁移: 现有 config.global.xxx → global/xxx 等

### C5 + C6: Config 路径扁平化 + 默认配置预填

**设计原则**：路径即身份。sandbox 专属 FUSE 已自带 agent_hash，路径中不重复。

**FUSE /config/ 目录结构**：
```
/config/
├── persona                       # Agent 级（隐式带 agent_hash）
├── tools                         
├── memory_sync.interval          
├── config                        
│
├── global/                       # 全局（agent_hash=NULL）
│   ├── streaming
│   ├── show_tool_calls
│   ├── heartbeat.interval
│   ├── session.auto_load
│   ├── session.summary_trigger_count
│   └── deep_thinking
│
├── channels/                     # 渠道（不再用 channel 字段）
│   ├── feishu/streaming
│   ├── wechat/streaming
│   └── web/streaming
│
├── tasks/
│   ├── default.output
│   ├── default.session_mode
│   └── default.pre_generate
│
└── platform/                     # 系统级，只读
    ├── fuse.timeout
    ├── cleanup.interval
    └── health_check.interval
```

**DB key 映射**：
```
FUSE /config/persona              → DB key = agents/{hash}/persona
FUSE /config/global/streaming     → DB key = global/streaming
FUSE /config/channels/feishu/x    → DB key = channels/feishu/x
```

**改动文件**：
vfs_fuse_daemon.py, agent_tools_service.py, virtual_filesystem.py,
agent_init_service.py, 数据迁移脚本

### C7. 微信扫码绑定前端入口

**问题**：`GET /api/v0.2/wechat/qrcode` 接口已存在，但 settings.html 整页 Mock，用户无法在网页上扫码绑定微信。

**实现**：
1. `templates/settings.html` 添加「绑定微信」区域：
   - 显示当前绑定状态
   - 「绑定微信」按钮 → 调 API 获取二维码
   - 展示二维码图片供用户扫码
   - 轮询扫码状态
2. 绑定的 WeChat 账号可在微信中直接与 Agent 对话

**文件**：`templates/settings.html`

---

## 完整 P0-P5 修复优先级

| 优先级 | 事项 | 文件 | 说明 |
|:------:|:-----|:-----|:------|
| **P0** | `/api/agent/status` 字段对齐 | `routers/feclaw_domain.py` | dashboard 统计卡片显示 `--` |
| **P0** | Dashboard Agent 列表动态加载 | `templates/dashboard.html` | 从 `/api/console/agents` 加载 |
| **P1** | 聊天 Agent 列表 + 历史动态加载 | `templates/chat.html` | 接入 `/api/chat/sessions` |
| **P2** | Files 页面接 API | `templates/files.html` | 操作按钮接 `/api/file` |
| **P3** | Settings 页面接 API + 微信绑定 | `templates/settings.html` | 接入 `/api/settings` + 微信 QR |
| **P4** | `/initialize` 加认证保护 | `templates/initialize.html` | 加 `Auth.checkAuthBeforeRender()` |
| **P5** | 清理死代码 | `routers/` | feclaw_chat_ui.py 等 |
