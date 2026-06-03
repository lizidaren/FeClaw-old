# SQLite → MySQL 数据迁移方案

> 作者: Ambient
> 日期: 2026-06-03

## 概览

将 FeClaw 后端数据库从 SQLite 迁移至 MySQL 8.0。迁移后继续使用 SQLAlchemy ORM，对应用代码无侵入。

### 迁移前后对比

| 项目 | 迁移前 | 迁移后 |
|:----|:------|:------|
| 数据库引擎 | SQLite 3 | MySQL 8.0 |
| 连接方式 | `sqlite:///data/feclaw.db` | `mysql+pymysql://feclaw@localhost/feclaw` |
| 存储位置 | 本地文件 `data/feclaw.db` | MySQL 服务 (localhost:3306) |
| ORM | SQLAlchemy | SQLAlchemy（无变化） |
| 模型定义 | `models/database.py` | 不变 |
| 查询代码 | 30 个服务文件 | 不变 |

### 关键原则

1. **数据零丢失**：每张表行数对比验证，迁移脚本失败时自动回滚
2. **ID 不变**：主键自增值保持连续，外键关系不受影响
3. **代码不动**：ORM 查询层不改一行，只更新 config 连接字符串
4. **停机时间 < 2 分钟**：2700 行数据，迁移脚本运行 < 1 秒

---

## 环境准备

### 前提条件

- [ ] MySQL 8.0 已安装并运行（`mysql -u feclaw -p feclaw` 可连）
- [ ] Redis 已安装并运行（`redis-cli ping` 返回 PONG）—— *非必需，可延后*
- [ ] Python 依赖：`pymysql` 已安装（`pip3 install pymysql`）
- [ ] 两个 MySQL 用户已创建：
  - `feclaw_migrate`@localhost（全权限，用于建表+迁移）
  - `feclaw`@localhost（最小权限，用于日常运行）

### 数据库初始状态确认

执行以下命令确认 `feclaw` 数据库已存在：

```bash
mysql -u feclaw -p -e "USE feclaw; SELECT DATABASE();"
# 应输出: DATABASE() → feclaw
```

确认当前数据库中没有任何表（如果是全新安装）：

```bash
mysql -u feclaw_migrate -p -e "USE feclaw; SHOW TABLES;"
# 应输出: Empty set（首次迁移）
```

---

## 迁移脚本设计

### 脚本位置

`scripts/migrate_sqlite_to_mysql.py` — 一次性迁移脚本，迁移完成后可删除。

### 脚本逻辑流程

```
1. ┌─ 连接 SQLite（源）──────┐
   │  engine = create_engine  │
   │  ("sqlite:///data/...)   │
   └──────────┬──────────────┘
              ↓
2. ┌─ 连接 MySQL（目标）─────┐
   │  engine = create_engine  │
   │  ("mysql+pymysql://...)  │
   └──────────┬──────────────┘
              ↓
3. ┌─ 验证 MySQL 无存量数据 ──┐
   │  防止覆盖已有数据        │
   └──────────┬──────────────┘
              ↓
4. ┌─ 在 MySQL 建表 ─────────┐
   │  Base.metadata.          │
   │  create_all(bind=mysql)  │
   └──────────┬──────────────┘
              ↓
5. ┌─ 逐表迁移数据 ──────────┐
   │  从 SQLite SELECT *     │
   │  → 直接 INSERT 到 MySQL  │
   └──────────┬──────────────┘
              ↓
6. ┌─ 修正自增基数 ──────────┐
   │  ALTER TABLE xxx         │
   │  AUTO_INCREMENT = N+1    │
   └──────────┬──────────────┘
              ↓
7. ┌─ 逐表对比验证 ──────────┐
   │  COUNT(*) 两边对比       │
   │  抽样检查最后一条记录    │
   └──────────┬──────────────┘
              ↓
8. ✅ 完成
```

### 迁移顺序

为防止外键约束冲突，迁移按**从依赖到被依赖**的反序写入，但先建好所有空表。

**MySQL 建表顺序**（SQLAlchemy `sorted_tables` 自动处理依赖顺序）：
1. 无外键的表先建
2. 有外键引用的后建

**数据迁移顺序**（同理，预防外键约束，但 MySQL 会逐行检查）：
- 可以禁用 `foreign_key_checks` 简化迁移：`SET FOREIGN_KEY_CHECKS = 0`

### ID 连续性处理

SQLite 的 `sqlite_sequence` 表记录了每个表的 `MAX(id)`。MySQL 迁移完后需要同步设置 `AUTO_INCREMENT`。

```python
# 对每个有自增 ID 的表
max_id = session.execute(
    text(f"SELECT COALESCE(MAX(id), 0) FROM {table.name}")
).scalar()
if max_id > 0:
    session.execute(
        text(f"ALTER TABLE {table.name} AUTO_INCREMENT = {max_id + 1}")
    )
```

---

## 迁移执行步骤（操作手册）

### 第 1 步：备份 SQLite

```bash
# 停后端
kill $(lsof -t -i:8080)

# 备份
cp data/feclaw.db data/feclaw.db.bak.$(date +%Y%m%d_%H%M%S)
```

### 第 2 步：切迁移用户

编辑 `.env`，切换连接字符串：

```ini
# .env
USE_MYSQL=true
DATABASE_URL=mysql+pymysql://feclaw_migrate:Dus8#Esq3@@localhost:3306/feclaw
```

### 第 3 步：运行迁移脚本

```bash
cd /home/lch/Projects/FeClaw
python3 scripts/migrate_sqlite_to_mysql.py
```

预期输出：

```
[迁移] 开始: SQLite → MySQL
[建表] 19 张表已创建
[迁移] users: 21 行 → 写入成功
[迁移] wechat_binding: 9 行 → 写入成功
...
[验证] 所有表数据一致 ✅
[迁移] 完成，耗时 0.34s
```

### 第 4 步：切回最小权限用户

`.env` 切回 `feclaw` 用户：

```ini
DATABASE_URL=mysql+pymysql://feclaw:E8%23%28%28oWuMj@localhost:3306/feclaw
```

### 第 5 步：重启后端

```bash
cd /home/lch/Projects/FeClaw
nohup python3 -m uvicorn main:app --host 0.0.0.0 --port 8080 > /tmp/backend.log 2>&1 &
```

### 第 6 步：验证

```bash
# API 是否正常
curl -s -o /dev/null -w "%{http_code}" http://localhost:8080/

# 用户是否能登录
# 打开浏览器访问 http://localhost:8080/

# 数据是否完整
python3 -c "
from models.database import SessionLocal, engine
conn = engine.connect()
import sqlalchemy as sa
result = conn.execute(sa.text('SELECT COUNT(*) FROM users'))
print('users 行数:', result.scalar())
result = conn.execute(sa.text('SELECT COUNT(*) FROM wechat_messages'))
print('wechat_messages 行数:', result.scalar())
"
```

### 第 7 步：保留备份

```bash
# 迁移成功后保留备份 1-2 天
mv data/feclaw.db data/feclaw.db.migrated.$(date +%Y%m%d)
# 如果一切正常，一周后可删除
```

---

## 回滚方案

如果迁移后发现数据异常，回滚步骤：

```bash
# 1. 停后端
kill $(lsof -t -i:8080)

# 2. 切回 SQLite
# .env 中改回：
USE_MYSQL=false

# 3. 恢复备份
cp data/feclaw.db.bak.* data/feclaw.db

# 4. 重启
nohup python3 -m uvicorn main:app --host 0.0.0.0 --port 8080 > /tmp/backend.log 2>&1 &
```

---

## 风险与应对

| 风险 | 概率 | 影响 | 应对 |
|:----|:----|:----|:-----|
| MySQL 字符集不匹配 | 低 | 中 | 指定 utf8mb4 |
| 自增 ID 冲突 | 低 | 高 | 迁移后验证 MAX(id) |
| 外键约束导致 INSERT 失败 | 低 | 高 | 迁移期间 SET FOREIGN_KEY_CHECKS=0 |
| 字段类型不兼容 | 低 | 中 | 在测试环境先跑一次 |
| 密码特殊字符 URL 解析错误 | 中 | 高 | URL encode + 验证连接 |

### 已知兼容的字段类型映射

| SQLite | MySQL | 兼容性 |
|:------|:------|:------|
| INTEGER | INT / BIGINT | ✅ 完全兼容 |
| TEXT | LONGTEXT / VARCHAR | ✅ 完全兼容 |
| REAL | DOUBLE | ✅ 完全兼容 |
| BOOL | BOOL / TINYINT | ✅ 兼容（SQLAlchemy 处理） |
| DATETIME | DATETIME | ✅ 完全兼容 |
| BLOB | LONGBLOB | ✅ 完全兼容 |
| JSON（存 TEXT） | JSON | ⚠️ SQLite 无原生 JSON，MySQL 可升级，不影响数据 |

---

## 迁移后注意事项

1. **MySQL 需要每天开机手动 `service mysql start`**（WSL2 无 systemd）
2. **`.env` 文件保护好**（数据库密码在里，已在 .gitignore）
3. **迁移用户 `feclaw_migrate` 保留**，仅在改模型时使用
4. **SQLite 备份**在 `data/` 目录保留至少一周，确认无误后删除

---

## 脚本源码

参见 `scripts/migrate_sqlite_to_mysql.py`（由 Claude Code 编写后审核）。
