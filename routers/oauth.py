"""
OAuth 路由
处理 OAuth 认证流程的 HTTP 接口
"""

import secrets
import time as _time
from datetime import datetime
from urllib.parse import urlparse
from fastapi import APIRouter, Request, HTTPException, Depends, Query
from fastapi.responses import RedirectResponse, JSONResponse
from typing import Dict, Any
import logging

from sqlalchemy import or_

from config import settings

from services.oauth_service import oauth_service
from models.database import get_db, SessionLocal, User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/oauth", tags=["OAuth"])

# 存储 state -> session 的临时映射（生产环境应使用 Redis）
# TODO: 进程内存存储，多 worker 部署需迁移到 Redis/DB；单进程部署可接受
oauth_states: Dict[str, Dict[str, Any]] = {}

# TODO: 授权码同样存在内存，多 worker 部署需迁移到 DB

STATE_MAX_AGE_SECONDS = 600


def _cleanup_expired_states(max_age_seconds: int = STATE_MAX_AGE_SECONDS):
    """清理过期的 OAuth state，防止内存泄漏"""
    now = datetime.utcnow()
    expired_keys = [
        key for key, data in oauth_states.items()
        if data.get("created_at") and (now - data["created_at"]).total_seconds() > max_age_seconds
    ]
    for key in expired_keys:
        oauth_states.pop(key, None)
    if expired_keys:
        logger.info(f"Cleaned up {len(expired_keys)} expired OAuth states")


def _is_safe_redirect(url: str) -> str:
    if not url or url.startswith('/'):
        return url
    parsed = urlparse(url)
    if not parsed.netloc:
        return url
    allowed_hosts = {'localhost', '127.0.0.1', '::1', 'feclaw.chat', 'firstentrance.net', 'app.firstentrance.net', 'feclaw.lizidaren.cn'}
    if parsed.netloc.split(':')[0] in allowed_hosts:
        return url
    return '/'


@router.get("/login")
async def oauth_login(request: Request):
    """
    OAuth 登录入口
    重定向到 Platform 登录页面
    """
    # 清理过期 state，防止内存泄漏
    _cleanup_expired_states()

    # 生成随机 state，防止 CSRF 攻击
    state = secrets.token_urlsafe(32)
    oauth_states[state] = {
        "created_at": datetime.utcnow(),
        "redirect_to": _is_safe_redirect(request.query_params.get("redirect_to", "/"))
    }

    # 生成授权 URL
    authorize_url = oauth_service.get_authorize_url(state)
    if not authorize_url:
        logger.warning("OAuth not configured, redirecting to login page")
        return RedirectResponse(url="/login", status_code=302)

    logger.warning(f"OAuth login initiated, state={state[:20]}...")
    logger.warning(f"States in dict: {len(oauth_states)} states")

    return RedirectResponse(url=authorize_url)


@router.get("/callback")
async def oauth_callback(
    code: str = Query(...),
    state: str = Query(...)
):
    """OAuth 回调处理（含性能日志）"""
    t0 = _time.time()
    _cleanup_expired_states()

    session_data = oauth_states.get(state)
    if session_data is None:
        logger.warning(f"OAuth callback: state not found. Received state={state[:20]}..., available states={list(oauth_states.keys())[:3]}")
        raise HTTPException(status_code=400, detail="Invalid state parameter")
    oauth_states.pop(state, None)
    logger.info(f"[PERF] state lookup: {(_time.time()-t0)*1000:.0f}ms")

    # 授权码换 token
    t1 = _time.time()
    try:
        token_data = await oauth_service.exchange_code_for_token(code)
    except Exception as e:
        logger.error(f"[PERF] Platform token exchange failed after {(_time.time()-t1)*1000:.0f}ms: {e}")
        raise HTTPException(status_code=502, detail="Platform 认证服务暂时不可用，请稍后重试")
    logger.info(f"[PERF] exchange_code_for_token: {(_time.time()-t1)*1000:.0f}ms")

    if token_data is None:
        raise HTTPException(status_code=400, detail="Failed to exchange code for token")

    access_token = token_data.get("access_token")

    # 验证 id_token
    id_token = token_data.get("id_token")
    t2 = _time.time()
    if id_token:
        id_payload = await oauth_service.verify_platform_jwt(id_token)
        if not id_payload:
            logger.warning(f"[PERF] verify_platform_jwt failed after {(_time.time()-t2)*1000:.0f}ms (skipped)")
        else:
            logger.info(f"[PERF] verify_platform_jwt: {(_time.time()-t2)*1000:.0f}ms")

    # 获取用户信息
    t3 = _time.time()
    try:
        user_info = await oauth_service.get_userinfo(access_token)
    except Exception as e:
        logger.error(f"Platform userinfo fetch failed: {e}")
        raise HTTPException(status_code=502, detail="Platform 用户信息服务暂时不可用，请稍后重试")

    if user_info is None:
        raise HTTPException(status_code=400, detail="Failed to get user info")

    # 创建或更新本地用户
    db = SessionLocal()
    try:
        platform_user_id = user_info.get("sub") or user_info.get("user_id")
        username = user_info.get("username") or user_info.get("name") or f"platform_{platform_user_id}"

        # 优先按 platform_user_id 匹配，再按 username 匹配
        existing = db.query(User).filter(
            or_(User.platform_user_id == platform_user_id, User.username == username)
        ).first()

        if existing:
            # 更新现有用户信息
            existing.platform_user_id = platform_user_id
            existing.email = user_info.get("email", existing.email)
            existing.is_admin = user_info.get("is_admin", False) or username == "admin"
            db.commit()
            db.refresh(existing)
            user = existing
            logger.info(f"Updated existing user from OAuth: {username}")
        else:
            # 创建新用户
            # 注意：本地用户不需要密码，因为认证由 Platform 处理
            from utils.auth import generate_salt, hash_password
            salt = generate_salt()
            dummy_password = hash_password(secrets.token_hex(32), salt)

            is_admin = user_info.get("is_admin", False) or username == "admin"
            user = User(
                username=username,
                platform_user_id=platform_user_id,
                password_hash=dummy_password,
                salt=salt,
                is_admin=is_admin
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            logger.info(f"Created new user from OAuth: {username}")
    finally:
        db.close()

    # 创建本地 JWT
    local_jwt = oauth_service.create_local_jwt({
        "sub": user.id,
        "username": user.username,
        "email": user_info.get("email"),
        "auth_method": "platform"
    })

    # 重定向到前端，携带 token
    redirect_to = _is_safe_redirect(session_data.get("redirect_to", "/"))

    # 构建 redirect URL，携带 token
    response = RedirectResponse(url=f"{redirect_to}?token={local_jwt}")

    # 同时设置 cookie（共享跨子域名）
    domain = f".{settings.FECLAW_DOMAIN}"
    response.set_cookie(
        key="feclaw_jwt",
        value=local_jwt,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
        domain=domain,
        max_age=settings.JWT_EXPIRE_HOURS * 3600,
    )

    return response


@router.post("/refresh")
async def oauth_refresh(
    request: Request,
    db = Depends(get_db)
):
    """
    刷新 OAuth token
    需要 Authorization header 或 cookie 中的 token
    """
    # 从 header 或 cookie 获取 token
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
    else:
        token = request.cookies.get("feclaw_jwt")

    if not token:
        raise HTTPException(status_code=401, detail="No token provided")

    # 解码当前 token
    from utils.auth import decode_jwt_token
    payload = decode_jwt_token(token)
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid token")

    # 创建新的 token
    new_token = oauth_service.create_local_jwt({
        "sub": payload.get("sub"),
        "username": payload.get("username"),
        "email": payload.get("email"),
        "auth_method": payload.get("auth_method", "platform")
    })

    return JSONResponse(content={
        "status": "success",
        "token": new_token
    })


@router.post("/logout")
async def oauth_logout(request: Request):
    """
    OAuth 注销
    清除本地 token cookie
    """
    response = JSONResponse(content={
        "status": "success",
        "message": "Logged out successfully"
    })

    # 清除 cookie
    response.delete_cookie(key="feclaw_jwt")

    return response


@router.get("/me")
async def oauth_me(
    request: Request,
    db = Depends(get_db)
):
    """
    获取当前登录用户信息
    """
    # 从 header 或 cookie 获取 token
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
    else:
        token = request.cookies.get("feclaw_jwt")

    if not token:
        raise HTTPException(status_code=401, detail="No token provided")

    # 解码 token
    from utils.auth import decode_jwt_token
    payload = decode_jwt_token(token)
    if payload is None:
        raise HTTPException(status_code=401, detail="Invalid token")

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token payload")

    # 获取用户
    try:
        user_id_int = int(user_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Invalid user ID in token")
    user = db.query(User).filter(User.id == user_id_int).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")

    return JSONResponse(content={
        "status": "success",
        "user": {
            "id": user.id,
            "username": user.username,
            "is_admin": user.is_admin,
            "created_at": user.created_at.isoformat() if user.created_at else None
        }
    })