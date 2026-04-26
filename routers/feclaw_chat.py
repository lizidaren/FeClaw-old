"""
FeClaw 流式聊天路由

POST /api/chat/stream - 流式聊天
GET /api/chat/sessions - 获取会话列表
GET /api/chat/sessions/{session_id} - 获取会话详情
DELETE /api/chat/sessions/{session_id} - 删除会话
"""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime
import json

from sqlalchemy.orm import Session
from models.database import SessionLocal, ConversationSession
from services.feclaw_chat_service import FeClawChatService, CHANNEL_WEB
from services.totp_service import totp_service


# 数据库依赖
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

router = APIRouter(tags=["FeClaw Chat"])


# ========== 请求模型 ==========

class ChatRequest(BaseModel):
    """聊天请求"""
    content: str
    session_id: Optional[str] = None
    image_url: Optional[str] = None  # 图片 URL（支持 base64 data URL）


class SessionResponse(BaseModel):
    """会话响应"""
    session_id: str
    message_count: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    topic: Optional[str] = None
    last_message: Optional[str] = None


class MessageResponse(BaseModel):
    """消息响应"""
    role: str
    content: str
    timestamp: Optional[str] = None


class SessionDetailResponse(BaseModel):
    """会话详情响应"""
    session_id: str
    message_count: int
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    topic: Optional[str] = None
    messages: List[MessageResponse] = []


# ========== 鉴权依赖 ==========

async def get_current_user(request: Request) -> int:
    """从 JWT 获取当前用户 ID"""
    auth_header = request.headers.get("Authorization", "")
    
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    
    token = auth_header[7:]
    
    try:
        payload = totp_service.verify_jwt(token)
        if not payload:
            raise HTTPException(status_code=401, detail="Invalid token")
        
        user_id = payload.get("user_id")
        
        if not user_id:
            raise HTTPException(status_code=401, detail="Invalid token payload")
        
        return int(user_id)
    
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Token verification failed: {str(e)}")


# ========== 路由 ==========

@router.post("/api/chat/stream")
async def chat_stream(
    request: ChatRequest,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    流式聊天 - 调用统一的 ChatService
    
    发送消息并返回 SSE 流式响应
    
    请求体:
    {
        "content": "你好",
        "session_id": "sess_xxx",  // 可选
        "image_url": "data:image/png;base64,..."  // 可选，支持 base64
    }
    
    SSE 事件:
    - event: token, data: {"content": "..."}
    - event: done, data: {"session_id": "...", "usage": {...}}
    - event: error, data: {"code": "...", "message": "..."}
    """
    import logging
    logger = logging.getLogger(__name__)
    logger.info(f"[chat_stream] user_id={user_id}, content={request.content[:50]}..., image_url={request.image_url[:50] if request.image_url else None}...")
    
    chat_service = FeClawChatService(db, user_id=user_id)
    
    return StreamingResponse(
        chat_service.chat_stream(request.content, request.session_id, request.image_url),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


@router.get("/api/chat/sessions", response_model=List[SessionResponse])
async def get_sessions(
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    获取会话列表
    
    返回用户的所有 Web 端会话
    """
    chat_service = FeClawChatService(db, user_id=user_id)
    sessions = chat_service.get_session_list(limit=50)
    
    result = []
    for session in sessions:
        result.append(SessionResponse(
            session_id=session["session_id"],
            message_count=session["message_count"],
            created_at=datetime.fromisoformat(session["created_at"]) if session.get("created_at") else None,
            updated_at=datetime.fromisoformat(session["updated_at"]) if session.get("updated_at") else None,
            topic="[web]",
            last_message=session.get("first_message")
        ))
    
    return result


@router.get("/api/chat/sessions/{session_id}", response_model=SessionDetailResponse)
async def get_session_detail(
    session_id: str,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    获取会话详情（包含消息历史）
    """
    chat_service = FeClawChatService(db, user_id=user_id)
    
    # 获取会话
    session = chat_service.get_session(session_id)
    if not session:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="Session not found")
    
    # 获取消息历史
    messages = session.get("messages", [])
    
    return SessionDetailResponse(
        session_id=session["session_id"],
        message_count=session["message_count"],
        created_at=datetime.fromisoformat(session["created_at"]) if session.get("created_at") else None,
        updated_at=datetime.fromisoformat(session["updated_at"]) if session.get("updated_at") else None,
        topic="[web]",
        messages=[
            MessageResponse(
                role=msg["role"],
                content=msg["content"],
                timestamp=msg.get("timestamp")
            )
            for msg in messages
        ]
    )


@router.delete("/api/chat/sessions/{session_id}")
async def delete_session(
    session_id: str,
    user_id: int = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    删除会话（归档）
    """
    session = db.query(ConversationSession).filter(
        ConversationSession.session_id == session_id,
        ConversationSession.user_id == user_id
    ).first()
    
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    
    session.is_archived = True
    db.commit()
    
    return {"status": "ok", "message": "Session archived"}
