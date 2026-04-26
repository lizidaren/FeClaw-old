"""
控制台 API 路由
用户管理自己的 Agent
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from typing import Optional, List
from datetime import datetime
import logging
import secrets

from models.database import get_db, User, AgentProfile
from models.agent_profile import AgentProfile
from services.agent_jwt_service import agent_jwt_service
from services.agent_init_service import agent_init_service
from services.totp_service import TOTPService
from utils.auth import get_current_user
from config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/console", tags=["Console"])


# ==========================================
# Agent 管理
# ==========================================

@router.get("/agents")
async def list_agents(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    列出用户的所有 Agent
    """
    agents = db.query(AgentProfile).filter(
        AgentProfile.user_id == user.id
    ).order_by(AgentProfile.created_at.desc()).all()

    return JSONResponse(content={
        "status": "success",
        "agents": [
            {
                "id": agent.id,
                "hash": agent.hash,
                "name": agent.name,
                "status": agent.status,
                "created_at": agent.created_at.isoformat() if agent.created_at else None,
                "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
            }
            for agent in agents
        ],
        "total": len(agents)
    })


@router.post("/agents")
async def create_agent(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    创建新的 Agent
    """
    # 获取请求体
    body = await request.json()
    name = body.get("name", "")

    # 生成唯一的 4 位 hash
    def generate_hash():
        return secrets.token_hex(2)  # 4 位十六进制

    # 确保 hash 唯一
    hash_value = generate_hash()
    max_attempts = 100
    attempts = 0

    while db.query(AgentProfile).filter(AgentProfile.hash == hash_value).first():
        hash_value = generate_hash()
        attempts += 1
        if attempts >= max_attempts:
            raise HTTPException(status_code=500, detail="Failed to generate unique hash")

    # 生成 TOTP secret
    totp_secret = TOTPService.generate_secret()

    # 创建 Agent
    agent = AgentProfile(
        user_id=user.id,
        hash=hash_value,
        totp_secret=totp_secret,
        name=name,
        status="pending",
        created_at=datetime.utcnow()
    )
    db.add(agent)
    db.commit()
    db.refresh(agent)

    logger.info(f"Created new agent: hash={agent.hash}, user_id={user.id}")

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            "totp_secret": agent.totp_secret,
            "created_at": agent.created_at.isoformat() if agent.created_at else None
        }
    })


@router.get("/agents/{agent_id}")
async def get_agent(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 详情
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            "totp_secret": agent.totp_secret,
            "created_at": agent.created_at.isoformat() if agent.created_at else None,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        }
    })


@router.put("/agents/{agent_id}")
async def update_agent(
    agent_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    更新 Agent 配置
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    # 获取请求体
    body = await request.json()

    # 更新允许的字段
    if "name" in body:
        agent.name = body["name"]

    if "status" in body:
        # 只允许特定状态
        valid_statuses = ["pending", "initialized", "suspended"]
        new_status = body["status"]
        if new_status not in valid_statuses:
            raise HTTPException(status_code=400, detail=f"Invalid status: {new_status}")
        agent.status = new_status

    agent.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(agent)

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            "updated_at": agent.updated_at.isoformat() if agent.updated_at else None
        }
    })


@router.delete("/agents/{agent_id}")
async def delete_agent(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    删除 Agent
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    # 删除 Agent
    db.delete(agent)
    db.commit()

    logger.info(f"Deleted agent: id={agent_id}, user_id={user.id}")

    return JSONResponse(content={
        "status": "success",
        "message": "Agent deleted successfully"
    })


@router.post("/agents/{agent_id}/token")
async def issue_agent_token(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    为 Agent 签发 JWT token
    用于 Agent 与外部系统交互
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    # 签发 Agent JWT
    token = agent_jwt_service.issue_agent_jwt(
        user_id=user.id,
        agent_id=agent.id,
        agent_hash=agent.hash,
        permissions=["chat", "upload", "session", "websocket"]
    )

    return JSONResponse(content={
        "status": "success",
        "token": token,
        "agent_hash": agent.hash,
        "expires_in": settings.JWT_EXPIRE_HOURS * 3600  # 秒
    })


@router.post("/agents/{agent_id}/initialize")
async def initialize_agent(
    agent_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    初始化 Agent

    创建 Agent 配置文件和 VFS 目录结构
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    if agent.status == "initialized":
        return JSONResponse(content={
            "status": "already_initialized",
            "message": "Agent already initialized",
            "agent_hash": agent.hash
        })

    # 获取可选的自定义配置
    body = await request.json() if request.headers.get("content-length") else {}
    persona = body.get("persona", None)
    tools_config = body.get("tools", None)
    agent_config = body.get("config", None)

    # 初始化 Agent
    result = agent_init_service.initialize_agent(
        db=db,
        agent=agent,
        persona=persona,
        tools_config=tools_config,
        agent_config=agent_config
    )

    return JSONResponse(content={
        "status": "success",
        "message": "Agent initialized successfully",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "status": agent.status,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        },
        "details": result
    })


@router.get("/agents/{agent_id}/status")
async def get_agent_status(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 状态

    包括 profile 文件和 VFS 目录状态
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    status_info = agent_init_service.get_agent_status(db, agent)

    return JSONResponse(content={
        "status": "success",
        "agent": {
            "id": agent.id,
            "hash": agent.hash,
            "name": agent.name,
            "db_status": agent.status,
            "created_at": agent.created_at.isoformat() if agent.created_at else None,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        },
        "initialization_status": status_info
    })


@router.get("/agents/{agent_id}/persona")
async def get_agent_persona(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent persona 内容
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    persona = agent_init_service.load_agent_persona(agent.hash)

    if persona is None:
        return JSONResponse(content={
            "status": "not_found",
            "message": "Persona file not found, agent may not be initialized"
        })

    return JSONResponse(content={
        "status": "success",
        "agent_hash": agent.hash,
        "persona": persona
    })


@router.get("/agents/{agent_id}/tools")
async def get_agent_tools(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 工具配置
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    tools = agent_init_service.load_agent_tools(agent.hash)

    if tools is None:
        return JSONResponse(content={
            "status": "not_found",
            "message": "Tools config not found, agent may not be initialized"
        })

    return JSONResponse(content={
        "status": "success",
        "agent_hash": agent.hash,
        "tools": tools
    })


@router.get("/agents/{agent_id}/config")
async def get_agent_config(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """
    获取 Agent 配置
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    config = agent_init_service.load_agent_config(agent.hash)

    if config is None:
        return JSONResponse(content={
            "status": "not_found",
            "message": "Config file not found, agent may not be initialized"
        })

    return JSONResponse(content={
        "status": "success",
        "agent_hash": agent.hash,
        "config": config
    })


# ==========================================
# Agent Session 管理
# ==========================================

@router.get("/agents/{agent_id}/sessions")
async def list_agent_sessions(
    agent_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0)
):
    """
    列出 Agent 的会话记录
    """
    agent = db.query(AgentProfile).filter(
        AgentProfile.id == agent_id,
        AgentProfile.user_id == user.id
    ).first()

    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    # 获取会话记录（使用 ConversationSession 表）
    from models.database import ConversationSession

    sessions = db.query(ConversationSession).filter(
        ConversationSession.user_id == user.id
    ).order_by(ConversationSession.updated_at.desc()).offset(offset).limit(limit).all()

    return JSONResponse(content={
        "status": "success",
        "sessions": [
            {
                "id": session.id,
                "session_id": session.session_id,
                "topic": session.topic,
                "message_count": session.message_count,
                "created_at": session.created_at.isoformat() if session.created_at else None,
                "updated_at": session.updated_at.isoformat() if session.updated_at else None,
                "is_archived": session.is_archived
            }
            for session in sessions
        ],
        "total": len(sessions)
    })


# ==========================================
# 用户信息
# ==========================================

@router.get("/user")
async def get_console_user(
    user: User = Depends(get_current_user)
):
    """
    获取控制台用户信息
    """
    return JSONResponse(content={
        "status": "success",
        "user": {
            "id": user.id,
            "username": user.username,
            "is_admin": user.is_admin,
            "created_at": user.created_at.isoformat() if user.created_at else None
        }
    })