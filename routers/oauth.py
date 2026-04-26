"""
OAuth 路由
处理 OAuth 认证流程的 HTTP 接口
"""

import secrets
from fastapi import APIRouter, Request, HTTPException, Depends, Query
from fastapi.responses import RedirectResponse, JSONResponse
from typing import Optional, Dict, Any
import logging

from services.oauth_service import oauth_service
from models.database import get_db, SessionLocal, User
from config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/oauth", tags=["OAuth"])

# 存储 state -> session 的临时映射（生产环境应使用 Redis）
oauth_states: Dict[str, Dict[str, Any]] = {}


@router.get("/login")
async def oauth_login(request: Request):
    """
    OAuth 登录入口
    重定向到 Platform 登录页面
    """
    # 生成随机 state，防止 CSRF 攻击
    state = secrets.token_urlsafe(32)
    oauth_states[state] = {
        "created_at": __import__('datetime').datetime.utcnow(),
        "redirect_to": request.query_params.get("redirect_to", "/")
    }

    # 生成授权 URL
    authorize_url = oauth_service.get_authorize_url(state)

    logger.info(f"OAuth login initiated, state={state}")

    return RedirectResponse(url=authorize_url)


@router.get("/callback")
async def oauth_callback(
    code: str = Query(...),
    state: str = Query(...)
):
    """
    OAuth 回调处理
    接收 Platform 的授权码，换取 token
    """
    # 验证 state
    session_data = oauth_states.get(state)
    if session_data is None:
        raise HTTPException(status_code=400, detail="Invalid state parameter")

    # 清理 state
    oauth_states.pop(state, None)

    # 用授权码换取 token
    token_data = await oauth_service.exchange_code_for_token(code)
    if token_data is None:
        raise HTTPException(status_code=400, detail="Failed to exchange code for token")

    access_token = token_data.get("access_token")
    refresh_token = token_data.get("refresh_token")

    # 获取用户信息
    user_info = await oauth_service.get_userinfo(access_token)
    if user_info is None:
        raise HTTPException(status_code=400, detail="Failed to get user info")

    # 创建或更新本地用户
    db = SessionLocal()
    try:
        platform_user_id = user_info.get("sub") or user_info.get("user_id")
        username = user_info.get("username") or user_info.get("name") or f"platform_{platform_user_id}"

        # 查找是否已有该 Platform 用户
        # 这里我们用一个简单的方式：username 存储为 platform_user_id
        user = db.query(User).filter(User.username == username).first()

        if user is None:
            # 创建新用户
            # 注意：本地用户不需要密码，因为认证由 Platform 处理
            from utils.auth import generate_salt, hash_password
            salt = generate_salt()
            dummy_password = hash_password(secrets.token_hex(32), salt)

            user = User(
                username=username,
                password_hash=dummy_password,
                salt=salt,
                is_admin=False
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
        "email": user_info.get("email")
    })

    # 重定向到前端，携带 token
    redirect_to = session_data.get("redirect_to", "/")

    # 构建 redirect URL，携带 token
    response = RedirectResponse(url=f"{redirect_to}?token={local_jwt}")

    # 同时设置 cookie
    response.set_cookie(
        key="auth_token",
        value=local_jwt,
        httponly=True,
        max_age=settings.JWT_EXPIRE_HOURS * 3600,
        expires=settings.JWT_EXPIRE_HOURS * 3600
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
        token = request.cookies.get("auth_token")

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
        "email": payload.get("email")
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
    response.delete_cookie(key="auth_token")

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
        token = request.cookies.get("auth_token")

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
    user = db.query(User).filter(User.id == int(user_id)).first()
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