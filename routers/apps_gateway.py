"""
Apps Gateway — Agent App 路由网关

处理 /apps/{app_id} 路径下的请求，按 routes.json 定义分派到 static / ai / code 处理器。

请求流程：
1. 从 Host 头提取 agent_hash（子域名机制）
2. 匹配 /apps/{app_id}/{path}
3. 加载 routes.json 决定怎么处理
"""

import json
import logging
from typing import Optional, Dict
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from routers.feclaw_domain import extract_hash_from_host, get_user_for_page
from services.apps_service import (
    handle_static, handle_ai, handle_code,
    get_app_config, list_registered_apps,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Apps 网关"])


def _get_agent_hash(request: Request) -> Optional[str]:
    """从请求 Host 提取 agent_hash"""
    host = request.headers.get("X-Forwarded-Host", "") or request.headers.get("host", "")
    return extract_hash_from_host(host)


# ── Agent API 端点 ─────────────────────────────────────


class RegisterRequest(BaseModel):
    """注册 App 请求"""
    app_id: str


@router.post("/api/apps/register")
async def api_register_app(body: RegisterRequest, request: Request):
    """注册 App（Route Register Tool 的后端接口）"""
    agent_hash = _get_agent_hash(request)
    if not agent_hash:
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    from services.apps_service import register_app
    result = register_app(agent_hash, body.app_id)
    if not result:
        raise HTTPException(status_code=400, detail=f"Failed to register app: {body.app_id}")

    return {"status": "registered", "app_id": body.app_id}


@router.delete("/api/apps/{app_id}")
async def api_unregister_app(app_id: str, request: Request):
    """注销 App"""
    agent_hash = _get_agent_hash(request)
    if not agent_hash:
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    from services.apps_service import unregister_app
    if unregister_app(agent_hash, app_id):
        return {"status": "unregistered", "app_id": app_id}
    raise HTTPException(status_code=404, detail=f"App not found: {app_id}")


@router.get("/api/apps")
async def api_list_apps(request: Request):
    """列出已注册的 App"""
    agent_hash = _get_agent_hash(request)
    if not agent_hash:
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    return {"apps": list_registered_apps(agent_hash)}


# ── 公开 App 访问路由 ─────────────────────────────────


class AiRequest(BaseModel):
    """AI 端点请求"""
    query: str = ""
    word: str = ""


@router.get("/apps/{app_id}")
@router.get("/apps/{app_id}/")
async def get_app_home(app_id: str, request: Request):
    """App 首页（自动 serve index.html）"""
    return await _route_request(app_id, "index.html", request, None)


@router.get("/apps/{app_id}/{path:path}")
async def get_app_path(app_id: str, path: str, request: Request):
    """App 路径路由"""
    return await _route_request(app_id, path, request, None)


@router.post("/apps/{app_id}/api/{path:path}")
async def post_app_api(
    app_id: str,
    path: str,
    request: Request,
    body: Optional[Dict] = None,
):
    """App API 端点（POST）"""
    return await _route_request(app_id, f"api/{path}", request, body)


async def _route_request(app_id: str, path: str, request: Request, body: Optional[Dict]) -> Response:
    """路由请求到对应的处理函数"""
    agent_hash = _get_agent_hash(request)
    if not agent_hash:
        raise HTTPException(status_code=400, detail="Invalid agent hash")

    config = get_app_config(agent_hash, app_id)
    if not config:
        raise HTTPException(status_code=404, detail=f"App '{app_id}' not found or not registered")

    routes = config.get("routes", [])
    if not routes:
        raise HTTPException(status_code=404, detail="No routes defined")

    # 匹配路由
    matched_route = None
    for route in routes:
        endpoint = route.get("endpoint", "").lstrip("/")
        if path == endpoint:
            matched_route = route
            break
        # 前缀匹配（如 /api/words → /api/{path}）
        if "/" in endpoint and endpoint.endswith("/{path}"):
            prefix = endpoint[:-6]  # 去掉 {path}
            if path.startswith(prefix):
                matched_route = route
                break

    if not matched_route:
        raise HTTPException(status_code=404, detail=f"No route for /{path}")

    # 执行中间件（auth 检查）
    route_middleware = matched_route.get("middleware", [])
    global_middleware = config.get("middleware", {})
    for mw_name in route_middleware:
        mw_config = global_middleware.get(mw_name, {})
        if not mw_config:
            continue
        mw_type = mw_config.get("type", "")
        if mw_type == "platform_auth":
            try:
                user_id = await get_user_for_page(request)
                if not user_id:
                    raise HTTPException(status_code=401, detail="Authentication required")
            except Exception:
                raise HTTPException(status_code=401, detail="Authentication required")
        elif mw_type == "bash":
            pass  # 未来支持 bash 鉴权脚本

    # 分派到对应处理器
    route_type = matched_route.get("type", "static")

    if route_type == "static":
        file_path = matched_route.get("file", "index.html")
        content, status_code, content_type = await handle_static(agent_hash, app_id, file_path, matched_route)
        if status_code != 200:
            return JSONResponse(content=content, status_code=status_code)
        return Response(content=content, media_type=content_type)

    elif route_type == "ai":
        if body is None:
            try:
                body = await request.json()
            except Exception:
                body = {}
        result, status_code = await handle_ai(agent_hash, app_id, body, matched_route)
        return JSONResponse(content=result, status_code=status_code)

    elif route_type == "code":
        if body is None:
            try:
                body = await request.json()
            except Exception:
                body = {}
        result, status_code = await handle_code(agent_hash, app_id, body, matched_route)
        return JSONResponse(content=result, status_code=status_code)

    raise HTTPException(status_code=400, detail=f"Unknown route type: {route_type}")
