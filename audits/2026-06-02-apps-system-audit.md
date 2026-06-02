# App 系统代码审计

## 🔴 阻断级（必须修）

### #1 AI 端点无速率限制
`handle_ai()` 每请求调一次 LLM API，无任何限制。攻击者或高频使用可快速烧光 API 额度。

**修复**: `apps_gateway.py` 加简单的 per-agent 令牌桶。

```python
# 模块级，简单实现
from collections import defaultdict
import time
_rate_limit_buckets: Dict[str, list] = defaultdict(list)

def _check_rate_limit(agent_hash: str, max_reqs: int = 30, window: int = 60) -> bool:
    now = time.time()
    bucket = _rate_limit_buckets[agent_hash]
    # 清理过期记录
    bucket[:] = [t for t in bucket if now - t < window]
    if len(bucket) >= max_reqs:
        return False
    bucket.append(now)
    return True
```

在 `_route_request` 中 AI/code 路由前调用。

### #2 AI 端点无超时
routes.json 配了 `timeout: 30`，但 `handle_ai()` 读了这个值后**没有传给 `chat_with_tools()`**。LLM 卡住会导致请求挂起。

**修复**: 加 `asyncio.timeout()` 或传给 `chat_with_tools`。

### #3 `_registered_apps` 无并发保护
模块级 `dict`，多个协程并发读写下可能数据损坏。

**修复**: 加 `threading.Lock` 或 `asyncio.Lock`。

## 🟡 重要级

### #4 `body: Optional[Dict]` 永远为 None
```python
async def post_app_api(..., body: Optional[Dict] = None):
```
FastAPI 不能自动将 JSON body 反序列化为 `Dict`。`body` 始终为 None，依赖 `_route_request` 里的 `await request.json()` 兜底。类型注解误导。

**修复**: 删掉 body 参数，在 `_route_request` 中统一读。

### #5 Path traversal 检查不够严谨
```python
if ".." in file_path: return error
```
%2e%2e%2f 经过 FastAPI URL 解析后应当已还原为 `../`，`..` 检查能覆盖。但仍可考虑用 `os.path.normpath` 做更强校验。

### #6 AiRequest 模型未使用
定义了 `class AiRequest` 但没有任何端点使用它。死代码。

### #7 code 脚本路径不落公共模板
`handle_code()` 的脚本读取只走了 `APPS_DIR/{app_id}/{script}`，没走 `PUBLIC_TEMPLATES_DIR` 回退。list_words.py 在公共模板里但 code 路由读不到。

## 🟢 建议级

| # | 问题 | 建议 |
|:-|:-----|:------|
| 8 | 无请求 body 大小限制 | code/ai 端点加最大 1MB 限制 |
| 9 | VFS 每次请求都新建 | 可缓存，但不影响功能 |
| 10 | app_id/agent_hash 未校验 | 正则 `^[a-z0-9-]+$` 过滤 |
| 11 | GET /apps 列表页应答缺少 charset | HTMLResponse 加 `charset=utf-8` |
| 12 | 无 `/apps/` 目录默认首页 | 当路径是目录时自动找 index.html |
