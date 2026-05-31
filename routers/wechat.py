"""
微信接入路由 (iLink协议)

提供微信登录、消息收发等功能
"""
import base64
import os
import pickle
import re
import threading
import traceback
from datetime import datetime

import asyncio
import aiohttp
import logging
from typing import Optional, List, Dict

from fastapi import APIRouter, Depends, HTTPException, status, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from models.database import get_db, User
from services.wechat_service import wechat_service, WeChatService
from services.llm_service import llm_service
from services.agent_service import AgentService
from config import settings
from services.chat_service import ChatService
from services.point_service import PointService
from utils.auth import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/wechat", tags=["微信接入"])

# ========== 微信去重前置钩子 ==========

async def wechat_dedup_hook(channel, meta, user_input):
    """WeChat 去重钩子：msg_id + 文本内容双重校验（AND 逻辑）

    pre_hook 规范：
        None=继续正常流程, ""=静默终止(重复消息),
        "文本"=回复文本并跳过LLM

    依赖 ChatHistory.wechat_msg_id 索引列（B-tree），避免全表扫描 JSON。
    """
    if channel != "wechat":
        return None

    from models.database import ChatHistory, SessionLocal

    wechat_meta = (meta or {}).get("wechat_metadata", {})
    msg_id = wechat_meta.get("msg_id")

    with SessionLocal() as db:
        # msg_id 检查（走索引列）
        msg_id_match = False
        if msg_id:
            existing = db.query(ChatHistory).filter(
                ChatHistory.channel == "wechat",
                ChatHistory.wechat_msg_id == msg_id,
            ).first()
            msg_id_match = existing is not None

        # 文本检查（仅上一条）
        recent = db.query(ChatHistory).filter(
            ChatHistory.channel == "wechat",
            ChatHistory.role == "user"
        ).order_by(ChatHistory.created_at.desc()).first()
        text_match = recent and recent.content == (user_input or "")

        # AND 逻辑
        if msg_id_match and text_match:
            return ""  # 静默终止：真重复

        if msg_id_match and not text_match:
            logger.warning(f"[WeChat] msg_id collision: {msg_id} but text differs")

        return None

# ========== 常量 ==========
# 历史消息压缩配置
MAX_HISTORY_MESSAGES = 30  # 保留的最大历史消息对数（超过则压缩前半部分）
COMPACT_ENABLED = True  # 启用地中海式压缩（超过阈值时压缩早期消息）


# ========== 历史消息压缩工具 ==========

def compact_messages(messages: List[Dict], max_pairs: int = MAX_HISTORY_MESSAGES) -> List[Dict]:
    """
    地中海式历史消息压缩。

    当对话历史超过 max_pairs 对消息时，将早期消息压缩为摘要，
    只保留最近的 max_pairs 对 + system prompt + compact 摘要。

    策略：
    - 如果消息对数（user+assistant 为一对）<= max_pairs，直接返回
    - 否则：保留最近 max_pairs 对消息 + 早期消息的压缩摘要
    - 摘要由 LLM 生成，描述早期对话的主题和关键结果
    """
    if not COMPACT_ENABLED or len(messages) <= max_pairs * 2:
        return messages

    # 分离 system prompt 和对话消息
    system_msg = messages[0] if messages and messages[0]["role"] == "system" else None
    conv_messages = messages[1:] if system_msg else messages

    # 计算当前消息对数（每对 = 1 user + 1 assistant，可能末尾有未配对的 user）
    # 我们按 user 消息计数来估算对数
    user_count = sum(1 for m in conv_messages if m["role"] == "user")
    if user_count <= max_pairs:
        return messages

    # 收集需要压缩的早期消息（从最老到倒数 max_pairs 个 user 之前的所有消息）
    early_messages = []
    recent_messages = []
    remaining_users = max_pairs

    for m in conv_messages:
        if m["role"] == "user":
            if remaining_users > 0:
                recent_messages.append(m)
                remaining_users -= 1
            else:
                early_messages.append(m)
        else:  # assistant
            if remaining_users > 0 or (len(recent_messages) > 0 and recent_messages[-1]["role"] == "assistant"):
                # 如果 recent_messages 最后是 assistant，直接追加；否则是新配对的 assistant
                if recent_messages and recent_messages[-1]["role"] == "assistant":
                    recent_messages.append(m)
                else:
                    recent_messages.append(m)
            else:
                early_messages.append(m)

    if not early_messages:
        return messages

    # 生成早期对话摘要
    early_summary = _summarize_messages(early_messages)

    # 构建压缩后的消息列表
    compact_msg = {
        "role": "system",
        "content": f"【早期对话摘要】以下是对当前对话早期部分的摘要：\n\n{early_summary}\n\n如需了解早期对话的详细内容，请另行询问。"
    }

    result = []
    if system_msg:
        result.append(system_msg)
    result.append(compact_msg)
    result.extend(recent_messages)

    logger.info(f"[COMPACT] 原始 {len(conv_messages)} 条对话 → 压缩为 {len(recent_messages)} 条近期 + 1 条摘要")
    logger.info(f"[COMPACT] {len(early_messages)} 条早期消息被压缩为摘要")

    return result


def _summarize_messages(messages: List[Dict]) -> str:
    """
    调用 LLM 生成早期对话摘要。

    返回一段简洁的摘要，描述：
    1. 对话的主要话题/任务
    2. 用户问了什么问题
    3. 助手给出了什么关键回答或执行了什么操作
    """
    if not messages:
        return "（无历史对话）"

    # 构建摘要提示
    conv_text = "\n".join(
        f"[{'用户' if m['role'] == 'user' else '助手'}] {m['content'][:200]}"
        + ("..." if len(m["content"]) > 200 else "")
        for m in messages[:40]  # 最多取前 40 条，避免 token 爆炸
    )

    summary_prompt = f"""请为以下对话生成一段简洁的摘要（100字以内），描述：
1. 对话的主要话题或任务
2. 用户问了什么关键问题
3. 助手给出了什么重要回答或执行了什么操作

对话内容：
{conv_text}

摘要："""

    try:
        # 同步调用 LLM（简短摘要，用量小）
        import threading
        result_holder = [None]
        error_holder = [None]

        def call_llm():
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                result_holder[0] = loop.run_until_complete(
                    llm_service.chat([{"role": "user", "content": summary_prompt}], stream=False)
                )
            except Exception as e:
                error_holder[0] = e

        t = threading.Thread(target=call_llm, daemon=True)
        t.start()
        t.join(timeout=10)

        if error_holder[0]:
            raise error_holder[0]
        summary = result_holder[0]
        if summary:
            summary = summary.strip()[:200]
            return summary if summary else "（对话内容摘要生成失败）"
        return "（对话内容摘要生成失败）"
    except Exception as e:
        logger.info(f"[COMPACT] 摘要生成失败: {e}")
        return f"（摘要生成失败，仅保留最近 {MAX_HISTORY_MESSAGES} 条消息）"


# ========== 请求/响应模型 ==========

class QRCodeResponse(BaseModel):
    """二维码响应"""
    qrcode_token: str
    qrcode_image: Optional[str] = None
    qrcode_url: Optional[str] = None


class QRCodeStatusResponse(BaseModel):
    """二维码状态响应"""
    status: str  # idle/waiting/scanned/confirmed/expired
    bot_token: Optional[str] = None
    ilink_bot_id: Optional[str] = None
    ilink_user_id: Optional[str] = None
    base_url: Optional[str] = None


class BindRequest(BaseModel):
    """绑定请求"""
    ilink_user_id: str
    agent_hash: str = ""  # which agent to bind to
    bot_token: Optional[str] = None
    ilink_bot_id: Optional[str] = None
    base_url: Optional[str] = None


class BindResponse(BaseModel):
    """绑定响应"""
    status: str
    message: str
    binding_id: Optional[int] = None


class WeChatMessageResponse(BaseModel):
    """微信消息响应"""
    id: int
    direction: str
    content: str
    message_type: str
    created_at: str


class SendMessageRequest(BaseModel):
    """发送消息请求"""
    to_user_id: str
    text: str
    context_token: Optional[str] = None


class SendMessageResponse(BaseModel):
    """发送消息响应"""
    status: str
    success: bool


class LoginStatusResponse(BaseModel):
    """登录状态响应"""
    logged_in: bool
    status: str = "idle"  # idle/waiting/scanned/confirmed/expired
    ilink_bot_id: Optional[str] = None
    ilink_user_id: Optional[str] = None


# ========== 全局变量 ==========

# 保存登录状态供轮询使用
_login_data: dict = {}


# ========== 路由 ==========

@router.get("/qrcode", response_model=QRCodeResponse)
async def get_qrcode(user: User = Depends(get_current_user)):
    """
    获取登录二维码

    返回二维码token和图片内容
    """
    try:
        qr_data = await wechat_service.get_qrcode()
        return QRCodeResponse(**qr_data)
    except Exception as e:
        logger.error(f"[WeChat] Failed to get qrcode: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"status": "error", "message": "获取二维码失败，请稍后重试"}
        )


@router.get("/status", response_model=QRCodeStatusResponse)
async def get_qrcode_status(user: User = Depends(get_current_user)):
    """
    检查登录状态

    轮询此接口直到 status 变为 confirmed
    """
    try:
        # 先获取二维码（如果还没有）
        token = wechat_service.login_state.get("qrcode_token")
        if not token:
            # 获取新二维码
            await wechat_service.get_qrcode()
            token = wechat_service.login_state.get("qrcode_token")

        status_data = await wechat_service.check_qrcode_status(token)
        logger.debug(f"[WeChat] /status returning: {status_data}")
        return QRCodeStatusResponse(**status_data)
    except ValueError as e:
        # 没有 token，返回 idle 状态
        logger.info(f"[WeChat] /status: no token, returning idle: {e}")
        return QRCodeStatusResponse(status="idle")
    except Exception as e:
        logger.error(f"[WeChat] Failed to check status: {e}", exc_info=True)
        error_msg = str(e) or type(e).__name__
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"status": "error", "message": error_msg}
        )


@router.post("/bind", response_model=BindResponse)
async def bind_wechat(request: BindRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    绑定微信账号

    在扫码确认后调用此接口完成绑定
    """
    try:
        # user 已通过 get_current_user 验证，直接使用
        current_user = user

        # 前端通过代理直接调 iLink 轮询状态，所以 _login_state 可能没同步
        # 不再依赖 _login_state["status"]，直接用请求数据绑定
        # 同时更新 _login_state（兼容其他端点）
        # 验证 agent_hash 属于当前用户
        if not request.agent_hash:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="agent_hash 不能为空，请从 Agent 设置页进入绑定"
            )
        from models.agent_profile import AgentProfile
        agent_owner = db.query(AgentProfile).filter(
            AgentProfile.hash == request.agent_hash,
            AgentProfile.user_id == current_user.id
        ).first()
        if not agent_owner:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Agent not found or does not belong to the current user"
            )

        login_data = {
            "bot_token": request.bot_token or "",
            "ilink_bot_id": request.ilink_bot_id or "",
            "ilink_user_id": request.ilink_user_id or "",
            "base_url": request.base_url or "",
            "agent_hash": request.agent_hash,
        }

        # 更新全局状态（供其他端点使用）
        wechat_service.login_state.update({
            "status": "confirmed",
            **login_data
        })

        binding = wechat_service.bind_user(
            user_id=current_user.id,
            wx_openid=request.ilink_user_id,
            login_data=login_data
        )

        # ========== Fake Login: 保存 SDK 凭证到 DB ==========
        # 构造 Credentials 对象并存入 WeChatBinding.ilink_token
        # 这样 start_polling() 会从 DB 加载凭证，SDK 的 start() 会跳过 login()
        wechat_service.save_sdk_credentials(
            user_id=current_user.id,
            bot_token=request.bot_token or "",
            ilink_bot_id=request.ilink_bot_id or "",
            ilink_user_id=request.ilink_user_id or "",
            base_url=request.base_url or "",
            agent_hash=request.agent_hash
        )

        # 启动消息接收（从 DB 加载凭证，无需传 login_data）
        await wechat_service.start_polling(user_id=current_user.id)

        # ========== 打招呼逻辑已禁用 ==========
        # # 确保工作区文件存在
        # ensure_agent_files(str(current_user.id), db)
        #
        # # 检查工作区是否已初始化
        # workspace_initialized = is_workspace_initialized(str(current_user.id))
        #
        # if workspace_initialized:
        #     # 工作区已初始化，发送打招呼消息
        #     try:
        #         greeting_msg = await _generate_greeting_message(str(current_user.id))
        #         if greeting_msg:
        #             await wechat_service.send_message(
        #                 to_user_id=request.ilink_user_id,
        #                 text=greeting_msg
        #             )
        #             logger.info(f"[WeChat] Sent greeting to {request.ilink_user_id}")
        #     except Exception as e:
        #         logger.error(f"[WeChat] Failed to send greeting: {e}")
        # else:
        #     # 未初始化，发送默认打招呼消息
        #     try:
        #         default_greeting = "你好！我是 Fe，很高兴认识你！我是一个AI学习助手，可以帮助你解答问题、制定学习计划等。有什么我可以帮助你的吗？"
        #         await wechat_service.send_message(
        #             to_user_id=request.ilink_user_id,
        #             text=default_greeting
        #         )
        #         logger.info(f"[WeChat] Sent default greeting to {request.ilink_user_id}")
        #     except Exception as e:
        #         logger.error(f"[WeChat] Failed to send default greeting: {e}")

        return BindResponse(
            status="success",
            message="绑定成功",
            binding_id=binding.id
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[WeChat] Failed to bind: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"status": "error", "message": "绑定失败，请稍后重试"}
        )


@router.get("/messages", response_model=List[WeChatMessageResponse])
async def get_messages(user: User = Depends(get_current_user), limit: int = 50, db: Session = Depends(get_db)):
    """
    获取聊天记录

    Args:
        limit: 返回条数
    """
    try:
        messages = wechat_service.get_messages(user.id, limit)
        return [WeChatMessageResponse(**msg) for msg in messages]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[WeChat] Failed to get messages: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"status": "error", "message": str(e)}
        )


@router.post("/send", response_model=SendMessageResponse)
async def send_message(request: SendMessageRequest, user: User = Depends(get_current_user)):
    """
    发送消息

    Args:
        to_user_id: 接收方用户ID
        text: 消息文本
        context_token: 上下文token
    """
    try:
        success = await wechat_service.send_message(
            to_user_id=request.to_user_id,
            text=request.text,
            context_token=request.context_token
        )
        return SendMessageResponse(
            status="success" if success else "error",
            success=success
        )
    except Exception as e:
        logger.error(f"[WeChat] Failed to send message: {e}")
        return SendMessageResponse(
            status="error",
            success=False
        )


@router.get("/login-status", response_model=LoginStatusResponse)
async def login_status(user: User = Depends(get_current_user)):
    """
    检查登录状态
    """
    login_state = wechat_service.login_state
    return LoginStatusResponse(
        logged_in=login_state.get("status") == "confirmed",
        ilink_bot_id=login_state.get("ilink_bot_id"),
        ilink_user_id=login_state.get("ilink_user_id")
    )


class BindingInfoResponse(BaseModel):
    """绑定信息响应"""
    bound: bool
    openid: Optional[str] = None
    ilink_bot_id: Optional[str] = None


@router.get("/binding", response_model=BindingInfoResponse)
async def get_binding_info(user: User = Depends(get_current_user)):
    """
    查询当前用户的微信绑定状态
    """
    binding = wechat_service.get_binding_by_user(user.id)
    if binding:
        return BindingInfoResponse(
            bound=True,
            openid=binding.wx_openid,
            ilink_bot_id=binding.ilink_bot_id,
        )
    return BindingInfoResponse(bound=False)


@router.post("/logout")
async def logout(user: User = Depends(get_current_user)) -> dict:
    """
    解绑微信 - 清除 bot 鉴权数据

    同时清理本地状态和数据库绑定记录
    """
    try:
        current_user = user

        # 1. 停止长轮询
        await wechat_service.stop_polling()

        # 2. 清除数据库绑定记录
        wechat_service.unbind_user(current_user.id)

        # 3. 重置本地状态
        wechat_service.reset_login_state()
        return {"status": "success", "message": "已解绑"}
    except Exception as e:
        logger.error(f"[WeChat] Failed to logout: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"status": "error", "message": str(e)}
        )


@router.delete("/unbind")
async def unbind_wechat(user: User = Depends(get_current_user)) -> dict:
    """
    解绑微信 - DELETE 方法（与前端对齐）
    """
    try:
        await wechat_service.stop_polling()
        wechat_service.unbind_user(user.id)
        wechat_service.reset_login_state()
        return {"status": "success", "message": "已解绑"}
    except Exception as e:
        logger.error(f"[WeChat] Failed to unbind: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"status": "error", "message": str(e)}
        )


def _auto_save_current_session(user_id: int, messages: List[dict]) -> str:
    """
    自动保存当前对话会话（带autosave前缀）

    Args:
        user_id: 用户ID
        messages: 消息列表

    Returns:
        新的session_id（带autosave前缀）
    """
    import uuid
    import json

    try:
        from models.database import ConversationSession, SessionLocal

        # 生成带autosave前缀的session_id
        autosave_id = f"autosave-{str(uuid.uuid4())[:16]}"
        messages_json = json.dumps(messages)

        db = SessionLocal()
        try:
            session = ConversationSession(
                session_id=autosave_id,
                user_id=user_id,
                messages=messages_json,
                summary=f"[自动保存] 用户于 {datetime.now().strftime('%Y-%m-%d %H:%M')} 的对话"
            )
            db.add(session)
            db.commit()
            return autosave_id
        finally:
            db.close()
    except Exception as e:
        logger.warning(f"[WeChat] Auto-save failed: {e}")
        return None


async def _download_image_base64(image_url: str) -> Optional[str]:
    """
    下载图片并转换为 base64 编码

    Args:
        image_url: 图片 URL

    Returns:
        base64 编码字符串，失败返回 None
    """
    import base64
    import httpx

    if not image_url:
        return None

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(image_url)
            response.raise_for_status()
            image_bytes = response.content
            return base64.b64encode(image_bytes).decode("utf-8")
    except Exception as e:
        logger.warning(f"[WeChat] Failed to download image: {e}")
        return None


async def _download_and_save_image_to_vfs(image_url: str, user_id: int, agent_hash: str = None) -> Optional[str]:
    """
    保存图片到 Agent VFS 工作区

    Args:
        image_url: 图片 URL 或 data:image/...;base64,... URI
        user_id: 用户 ID（仅用于去重）
        agent_hash: Agent hash（用于确定存储路径）

    Returns:
        VFS 文件路径，失败返回 None
    """
    import base64
    import time

    if not image_url:
        return None

    try:
        # 处理 data URI 或直接 URL
        if image_url.startswith('data:'):
            header, data = image_url.split(',', 1)
            image_bytes = base64.b64decode(data)
        else:
            import httpx
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.get(image_url)
                response.raise_for_status()
                image_bytes = response.content

        # 图片去重
        from services.vfs_image_dedup import VFSImageDeduplicationService
        dedup = VFSImageDeduplicationService(user_id=str(user_id), agent_hash=agent_hash)
        existing_path = dedup.find_duplicate(image_bytes)
        if existing_path:
            logger.info(f"[WeChat] Image deduplicated: reusing {existing_path}")
            return existing_path

        # 生成文件名
        timestamp = int(time.time() * 1000)
        filename = f"temp_{timestamp}.png"
        vfs_path = f"/workspace/images/{filename}"

        # 写入文件
        from services.storage_service import StorageService
        storage = StorageService()
        if agent_hash:
            # 保存到 Agent 工作区（FUSE 可见）
            abs_key = f"feclaw/agents/{agent_hash}/workspace/images/{filename}"
        else:
            # 回退：保存到用户工作区
            abs_key = f"feclaw/user_workspaces/{user_id}/workspace/images/{filename}"
        vfs_path = f"/workspace/images/{filename}"
        storage.upload_file(
            file_bytes=image_bytes,
            key=abs_key
        )
        
        # 注册图片到去重清单
        dedup.register_image(vfs_path, image_bytes)

        logger.info(f"[WeChat] Saved image to VFS: {vfs_path}")
        return vfs_path

    except Exception as e:
        logger.warning(f"[WeChat] Failed to save image to VFS: {e}")
        return None


# ========== 消息处理集成 ==========

_message_handler_setup = False


async def setup_message_handler():
    """设置消息处理器 - 对接 AI 服务（防止重复注册）"""
    global _message_handler_setup
    if _message_handler_setup:
        return
    _message_handler_setup = True

    # 纯图片（无文字）缓存：user_id → {"path": ..., "desc": ...}
    # 图片先到时缓存3D描述，等用户文字来了再注入
    _PENDING_IMAGE_CACHE: Dict[str, dict] = {}
    _PENDING_IMAGE_LOCK = threading.Lock()

    async def handle_wechat_message(msg: dict):
        """处理微信消息"""
        import json as _json  # noqa
        import time as _time
        _trace_ts = int(_time.time() * 1000)
        _trace_dir = f"/tmp/wechat_trace/{_trace_ts}"
        os.makedirs(_trace_dir, exist_ok=True)
        _trace_log = []
        def _trace(desc, **kv):
            entry = {"step": desc}
            entry.update(kv)
            _trace_log.append(entry)
            extra = " | ".join(f"{k}={v}" for k, v in kv.items()) if kv else ""
            line = f"[WX_TRACE] {desc}"
            if extra:
                line += f" | {extra}"
            logger.debug(line)
        # 性能计时
        _t0 = _time.time()
        _timing = {"entry": _t0}
        def _log_perf(stage: str):
            elapsed = _time.time() - _t0
            logger.info(f"[PERF] handle_wechat_message: {stage} ({elapsed:.2f}s from entry)")
            _timing[stage] = elapsed

        _log_perf("msg_received")
        def _write_trace_json():
            try:
                _trace_file = os.path.join(_trace_dir, "trace.json")
                _safe_msg = {}
                for _k, _v in msg.items():
                    try:
                        if isinstance(_v, bytes):
                            _safe_msg[_k] = f"<bytes len={len(_v)}>"
                        elif isinstance(_v, (str, int, float, bool, type(None))):
                            _safe_msg[_k] = _v
                        else:
                            _safe_msg[_k] = str(_v)[:500]
                    except Exception:
                        _safe_msg[_k] = "<unserializable>"
                with open(_trace_file, "w", encoding="utf-8") as _f:
                    _json.dump({"timestamp": _trace_ts, "trace": _trace_log, "msg": _safe_msg}, _f, ensure_ascii=False, indent=2, default=str)
                _raw_file = os.path.join(_trace_dir, "full_msg.json")
                with open(_raw_file, "w", encoding="utf-8") as _f:
                    _json.dump(msg, _f, ensure_ascii=False, indent=2, default=str)
            except Exception:
                pass
        _trace("handle_wechat_message 入口",
               ct=msg.get('content_type'),
               url=str(msg.get('image_url'))[:80] if msg.get('image_url') else None,
               media=str(msg.get('_media_info'))[:200] if msg.get('_media_info') else None)
        try:
            _trace("try 外层开始")
            msg_type = msg.get("msg_type")
            from_user_id = msg.get("from_user_id")
            content = msg.get("content", {})
            context_token = msg.get("context_token")
            # 注意：msg 里有两层 content_type
            # 1. msg["content_type"] - 我们设置的语义类型（text/image/voice）
            # 2. msg["raw"]["content_type"] - SDK 协议的字段，不要混淆
            # 因此先取 msg 层，再用 raw 取 image_url
            content_type = msg.get("content_type", "text")
            raw_msg = msg.get("raw", {})
            # 优先使用 msg 层的 image_url（已由 wechat_service 保存到 VFS）
            image_url = msg.get("image_url") or None
            if not image_url:
                # 回退：从 raw 消息中提取（旧 SDK 格式）
                images = raw_msg.get("images", [])
                image_url = images[0].get("url") if images else None
                _trace("分支: image_url为空, 从raw提取", image_url=str(image_url)[:80] if image_url else None)
            else:
                _trace("分支: image_url 已有值", image_url=str(image_url)[:80])
            _trace("关键变量提取完成",
                   from_user_id=str(from_user_id)[:30] if from_user_id else None,
                   content_type=content_type,
                   is_image=(content_type == "image"),
                   user_input_raw=str(msg.get("text", ""))[:50] if msg.get("text") else None,
                   image_url=str(image_url)[:80] if image_url else None,
                   msg_type=msg_type)
            # 调试：打印完整的msg内容
            import json
            debug_msg = {
                "content_type": content_type,
                "image_url": image_url,
                "raw_keys": list(raw_msg.keys()) if isinstance(raw_msg, dict) else type(raw_msg),
                "msg_text": msg.get("text", "")[:50] if msg.get("text") else None
            }
            logger.debug(f"[WeChat] 消息调试: {json.dumps(debug_msg, ensure_ascii=False)}")
            logger.debug(f"[WeChat] DEBUG raw images: {images if 'images' in dir() and 'images' in locals() else '(not set)'}, extracted url: {image_url}")
            logger.debug(f"[WeChat] DEBUG raw keys: {list(raw_msg.keys()) if isinstance(raw_msg, dict) else 'not dict'}")

            logger.debug(f"[WeChat] handle_wechat_message: START for {from_user_id}")

            # 只处理用户消息
            if msg_type != 1:
                _trace("分支: msg_type != 1, 忽略返回", msg_type=msg_type)
                logger.info(f"[WeChat] Ignoring non-user message type: {msg_type}")
                _trace("return 前: 非用户消息类型")
                _write_trace_json()
                return

            # 获取用户输入
            if isinstance(content, dict):
                user_input = content.get("text", "")
                _trace("分支: content 是 dict", user_input=user_input[:50] if user_input else "")
            else:
                user_input = str(content)
                _trace("分支: content 不是 dict, str()转换", user_input=user_input[:50])

            # 判断是否为图片消息（content_type == "image" 表示 SDK 检测到图片）
            is_image = content_type == "image"
            logger.debug(f"[WeChat] handle_wechat_message [{msg.get('_trace_id', 'N/A')}]: content_type={content_type}, image_url={image_url}")

            # 预先查找绑定（CDN 下载需要 user_id）
            binding = wechat_service.get_binding_by_ilink_user_id(from_user_id)
            internal_user_id = binding.user_id if binding else None
            _trace("binding 查找结果",
                   from_user_id=str(from_user_id)[:30] if from_user_id else None,
                   binding_found=binding is not None,
                   internal_user_id=internal_user_id,
                   agent_hash=binding.agent_hash if binding else None)

            # 如果是图片但没有 image_url，检查是否有 media 信息可以下载
            if is_image:
                _trace("分支: is_image=True, 进入图片处理")
                # Debug: save msg dict to pickle for offline debugging (gated by env var)
                if os.environ.get("FECLAW_DEBUG_PICKLE"):
                    _trace("分支: FECLAW_DEBUG_PICKLE 已设置, 保存 pickle")
                    try:
                        _trace("try pickle dump 开始", path='/tmp/wechat_image_msg.pkl')
                        with open('/tmp/wechat_image_msg.pkl', 'wb') as f:
                            pickle.dump(msg, f)
                        _trace("try pickle dump 成功")
                        logger.debug(f"[WeChat] Pickled msg to /tmp/wechat_image_msg.pkl, content_type={msg.get('content_type')}")
                    except Exception as e:
                        _trace("except pickle dump 失败", error=str(e)[:100])
                        logger.debug(f"[WeChat] Pickle failed: {e}")

                if not image_url:
                    _trace("分支: is_image 但 image_url 为空, 检查 CDN media")
                    media_info = msg.get("_media_info")
                    media = None
                    logger.debug(f"[WeChat] Image detected, media_info={media_info is not None}, is_image={is_image}")
                    if media_info:
                        _trace("分支: media_info 存在", media_info_type=str(type(media_info)))
                        logger.debug(f"[WeChat] CDN media_info: type={type(media_info)}")
                        if isinstance(media_info, dict):
                            media = media_info.get("media")
                            _trace("分支: media_info 是 dict", media_type=str(type(media)) if media else "None")
                        else:
                            media = getattr(media_info, 'media', None)
                            _trace("分支: media_info 是 object", media_type=str(type(media)) if media else "None")
                    else:
                        _trace("分支: media_info 不存在")
                    # CDN 下载：使用 media.encrypt_query_param 和 media.aes_key
                    if media:
                        encrypt_query_param = getattr(media, 'encrypt_query_param', None)
                        # aes_key 的取值层级（SDK 协议）：
                        # image_item.aeskey → ImageContent.aes_key (优先)
                        # image_item.media.aes_key → CDNMedia.aes_key (可能为空字符串)
                        aes_key = (media_info.get("aes_key") if isinstance(media_info, dict) else getattr(media_info, 'aes_key', None)) or getattr(media, 'aes_key', None) or None
                        _trace("CDN 参数提取",
                               encrypt_query_param=repr(encrypt_query_param[:20] if encrypt_query_param else None),
                               aes_key=repr(aes_key[:20] if aes_key else None))
                        if encrypt_query_param and aes_key:
                            _trace("分支: encrypt_query_param 和 aes_key 都有, 进入 CDN 下载")
                            try:
                                _trace("try CDN 下载开始")
                                from urllib.parse import quote
                                cdn_url = f"https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param={quote(encrypt_query_param)}"
                                logger.debug(f"[WeChat] CDN URL: {cdn_url[:80]}...")
                                async with aiohttp.ClientSession() as session:
                                    async with session.get(cdn_url) as resp:
                                        ciphertext = await resp.read()
                                        logger.debug(f"[WeChat] Downloaded {len(ciphertext)} bytes, status={resp.status}")
                                if ciphertext and len(ciphertext) > 100:
                                    _trace("分支: CDN 下载成功", ciphertext_len=len(ciphertext), status=resp.status)
                                    import time as _time
                                    ts = int(_time.time() * 1000)
                                    cdn_dir = "/tmp/wechat_cdn"
                                    os.makedirs(cdn_dir, exist_ok=True)
                                    _enc_path = os.path.join(cdn_dir, f"cdn_{ts}_encrypted.bin")
                                    _trace("save 前: 写入加密 CDN 数据", path=_enc_path, size=len(ciphertext))
                                    with open(_enc_path, "wb") as f:
                                        f.write(ciphertext)
                                    _trace("save 后: 加密 CDN 数据已保存")
                                    logger.info(f"[WeChat] Saved encrypted CDN data: {_enc_path} ({len(ciphertext)} bytes)")

                                    import base64
                                    from services.wechatbot_sdk.crypto import decrypt_aes_ecb
                                    from services.wechatbot_sdk.crypto import decode_aes_key
                                    key = decode_aes_key(aes_key)
                                    plaintext = decrypt_aes_ecb(ciphertext, key)
                                    _trace("CDN 解密完成", plaintext_len=len(plaintext))
                                    logger.debug(f"[WeChat] Decrypted to {len(plaintext)} bytes")

                                    _dec_path = os.path.join(cdn_dir, f"cdn_{ts}_decrypted.png")
                                    _trace("save 前: 写入解密 CDN 数据", path=_dec_path, size=len(plaintext))
                                    with open(_dec_path, "wb") as f:
                                        f.write(plaintext)
                                    _trace("save 后: 解密 CDN 数据已保存")
                                    logger.info(f"[WeChat] Saved decrypted CDN data: {_dec_path} ({len(plaintext)} bytes)")
                                    if internal_user_id and binding and binding.agent_hash:
                                        _trace("分支: 有 internal_user_id/agent_hash, VFS 保存图片",
                                               internal_user_id=internal_user_id,
                                               agent_hash=binding.agent_hash)
                                        _trace("save 前: _download_and_save_image_to_vfs")
                                        vfs_path = await _download_and_save_image_to_vfs(
                                            f"data:image/png;base64,{base64.b64encode(plaintext).decode()}",
                                            internal_user_id,
                                            agent_hash=binding.agent_hash
                                        )
                                        _trace("save 后: _download_and_save_image_to_vfs", vfs_path=vfs_path)
                                        if vfs_path:
                                            _trace("分支: VFS 保存成功", vfs_path=vfs_path)
                                            image_url = vfs_path
                                            
                                            # 延时 3D 预识别（只有当有上下文对话框才立即跑）
                                            image_desc = None
                                            _do_3d_now = None
                                            try:
                                                from models.database import WeChatMessage, SessionLocal
                                                _db = SessionLocal()
                                                try:
                                                    _recent = _db.query(WeChatMessage).filter(
                                                        WeChatMessage.binding_id == binding.id,
                                                    ).order_by(WeChatMessage.created_at.desc()).limit(2).all()
                                                    if len(_recent) >= 2 and _recent[0].direction == "sent":
                                                        _do_3d_now = True
                                                finally:
                                                    _db.close()
                                            except Exception:
                                                pass
                                            if _do_3d_now:
                                                try:
                                                    from services.image_describer import describe_image
                                                    _trace("Pre-LLM 描述开始")
                                                    image_desc = await describe_image(plaintext, timeout=15.0)
                                                    if image_desc:
                                                        _log_perf("pre_llm_desc_done")
                                                        logger.info(f"[PERF] Pre-LLM desc: OK ({len(image_desc)} chars)")
                                                    else:
                                                        logger.info("[PERF] Pre-LLM desc: empty result")
                                                except Exception as e:
                                                    _trace("Pre-LLM 描述异常", error=str(e)[:60])
                                            else:
                                                logger.info("[PERF] Pre-LLM desc: skipped (no context, deferred)")

                                            # 用 prefix 格式作为 user_input，这样保存到历史记录时更清晰
                                            user_input = (
                                                f'用户给你发送了一张图片，已保存到"{vfs_path}"。\n'
                                                + (f'图片概述: {image_desc}\n\n' if image_desc else '')
                                                + '（以上为预识别描述，供参考）\n'
                                                + '⚠️ 后续任何工具调用中如需引用此图片，必须使用上述路径的值，不得使用其他路径或自己构造路径（如 current_image.png 等）。'
                                            )
                                            logger.debug(f"[WeChat] Image saved to VFS: {vfs_path}")
                                            # 更新数据库中的消息内容（使用同样格式）
                                            # 使用 internal_user_id 查找 binding（更可靠）
                                            if internal_user_id:
                                                _trace("分支: internal_user_id 存在, 更新 DB 消息")
                                                binding_for_update = wechat_service.get_binding_by_user(internal_user_id)
                                                if binding_for_update:
                                                    _trace("分支: binding_for_update 存在, 执行 update_message_content")
                                                    wechat_service.update_message_content(
                                                        binding_for_update.id,
                                                        "[image]",
                                                        user_input
                                                    )
                                                else:
                                                    _trace("分支: binding_for_update 不存在")
                                                    logger.debug(f"[WeChat] No binding found for internal_user_id={internal_user_id}")
                                            else:
                                                _trace("分支: internal_user_id 为空")
                                                logger.debug(f"[WeChat] internal_user_id is None")
                                        else:
                                            _trace("分支: VFS 保存失败")
                                    else:
                                        _trace("分支: 缺少 internal_user_id/agent_hash, 跳过 VFS 保存",
                                               internal_user_id=internal_user_id,
                                               has_binding=binding is not None,
                                               has_agent_hash=bool(binding.agent_hash if binding else None))
                                else:
                                    _trace("分支: CDN 下载内容无效", ciphertext_len=len(ciphertext) if ciphertext else 0)
                                    logger.debug(f"[WeChat] Download failed or token expired")
                            except Exception as e:
                                _trace("except CDN 下载异常", error=str(e)[:100])
                                logger.debug(f"[WeChat] Download error: {e}")
                        else:
                            _trace("分支: encrypt_query_param 或 aes_key 缺失")
                            logger.debug(f"[WeChat] media missing download_url or key3")
                    else:
                        _trace("分支: media 不存在")
                else:
                    _trace("分支: is_image 但 image_url 已存在, 跳过 CDN")

            if is_image and (not user_input or user_input in ("[image]", "[图片]")):
                _trace("分支: 图片消息 user_input 为空或占位符", user_input=user_input, image_url=str(image_url)[:80] if image_url else None)
                # 如果 CDN 下载没执行但有 image_url（已由 wechat_service 保存）
                if image_url:
                    _trace("分支: 有 image_url, 检查上下文决定是否继续")
                    image_desc = msg.get("_image_description")
                    if image_desc:
                        logger.info(f"[PERF] Using pre-LLM desc from wechat_service ({len(image_desc)} chars)")
                        _log_perf("pre_llm_desc_done")

                    # 检查是否有近期上下文（最近有任意已读消息）
                    _has_recent_context = False
                    try:
                        from models.database import WeChatMessage, SessionLocal
                        db = SessionLocal()
                        try:
                            recent_msgs = db.query(WeChatMessage).filter(
                                WeChatMessage.binding_id == binding.id,
                            ).order_by(WeChatMessage.created_at.desc()).limit(1).all()
                            # 只要有 1 条以上消息就算有上下文（不限制方向）
                            if len(recent_msgs) >= 1:
                                _has_recent_context = True
                        finally:
                            db.close()
                    except Exception:
                        pass

                    if _has_recent_context:
                        # 有上下文→尝试获取/生成图片描述
                        if not image_desc and image_url:
                            # 没有预识别结果 → 从已保存路径读图跑 4D/3D
                            try:
                                from config import settings
                                from services.storage_service import StorageService
                                _storage = StorageService()
                                _rel = image_url.lstrip("/")
                                _cos_key = f"{settings.TENCENT_COS_PREFIX}agents/{binding.agent_hash}/workspace/{_rel}"
                                _img_data = _storage.get_file_content(_cos_key)
                                if _img_data:
                                    _sr_on = False
                                    try:
                                        from models.database import AgentProfile, SessionLocal
                                        _sdb = SessionLocal()
                                        try:
                                            _ap = _sdb.query(AgentProfile).filter(
                                                AgentProfile.hash == binding.agent_hash
                                            ).first()
                                            if _ap:
                                                _sr_on = _ap.sr_enabled
                                        finally:
                                            _sdb.close()
                                    except Exception:
                                        pass
                                    if not _sr_on:
                                        from services.image_describer import describe_image_4d
                                        _pre_desc = await asyncio.wait_for(
                                            describe_image_4d(_img_data, timeout=15.0), timeout=15.0
                                        )
                                        if _pre_desc:
                                            image_desc = _pre_desc
                                            logger.info(f"[PERF] 4D on-the-fly for ctx image ({len(_pre_desc)} chars)")
                                    else:
                                        from services.image_describer import describe_image
                                        _pre_desc = await asyncio.wait_for(
                                            describe_image(_img_data, timeout=15.0), timeout=15.0
                                        )
                                        if _pre_desc:
                                            image_desc = _pre_desc
                            except Exception:
                                pass

                        user_input = (
                            f'用户给你发送了一张图片，已保存到"{image_url}"。\n'
                            + (f'图片概述: {image_desc}\n\n' if image_desc else '')
                            + "（以上为预识别描述，供参考）\n"
                            + "⚠️ 后续任何工具调用中如需引用此图片，必须使用上述路径的值，不得使用其他路径或自己构造路径（如 current_image.png 等）。"
                        )
                        logger.warning(f"[WeChat] Image with context, passing to LLM: desc={len(image_desc or '')} chars")
                    else:
                        # 无上下文→缓存，预识别 + 回复并行
                        # SR ON: 3D + SR 并行；SR OFF: 等待4D → 主模型
                        _pre_task = None
                        _sr_enabled = False
                        try:
                            from models.database import SessionLocal, AgentProfile
                            _db = SessionLocal()
                            try:
                                _ap = _db.query(AgentProfile).filter(
                                    AgentProfile.hash == binding.agent_hash
                                ).first()
                                if _ap:
                                    _sr_enabled = _ap.sr_enabled
                            finally:
                                _db.close()
                        except Exception:
                            pass

                        with _PENDING_IMAGE_LOCK:
                            _PENDING_IMAGE_CACHE[from_user_id] = {
                            "path": image_url,
                            "desc": None  # 预识别完成后回填
                        }

                        if _sr_enabled:
                            # SR ON: 3D + SR → SR 生成人设回复，预识别异步缓存
                            try:
                                _img_bytes = locals().get("plaintext") or None
                                if _img_bytes:
                                    from services.image_describer import describe_image
                                    _pre_task = asyncio.create_task(describe_image(_img_bytes, timeout=15.0))
                            except Exception:
                                pass

                            try:
                                from services.smart_router import SmartRouter
                                _persona_parts = []
                                if _ap:
                                    _persona_parts.append(f"名称：{_ap.name}")
                                    if _ap.description:
                                        _persona_parts.append(f"简介：{_ap.description}")
                                try:
                                    from services.agent_tools_service import AgentToolsService
                                    _tools = AgentToolsService(binding.agent_hash)
                                    _soul = _tools.vfs.cat("/workspace/agent/soul.md")
                                    if _soul and not _soul.startswith('Error'):
                                        _persona_parts.append(f"人格：{_soul[:500]}")
                                except Exception:
                                    pass
                                _persona = "\n".join(_persona_parts) if _persona_parts else None
                                _sr_router = SmartRouter()
                                _sr_dec = await _sr_router.route(
                                    text="", context=None,
                                    image_info={"has_image": True, "description": ""},
                                    persona=_persona,
                                )
                                _reply_text = _sr_dec.direct_reply or "收到图片📸"
                            except Exception:
                                _reply_text = "收到图片📸"

                            # 预识别回填缓存
                            if _pre_task:
                                try:
                                    _pre_desc = await asyncio.wait_for(_pre_task, timeout=15.0)
                                    if _pre_desc:
                                        with _PENDING_IMAGE_LOCK:
                                            _PENDING_IMAGE_CACHE[from_user_id]["desc"] = _pre_desc
                                except Exception:
                                    pass

                            await wechat_service.send_message(
                                to_user_id=from_user_id,
                                text=_reply_text,
                                context_token=context_token
                            )
                            asyncio.create_task(
                                wechat_service.send_typing(from_user_id, context_token)
                            )
                            logger.warning(f"[WeChat] Image no-context, SR replied with '{_reply_text}', 3D cached")
                            _trace("return 前: SR ON 无上下文，等待用户文字")
                            _write_trace_json()
                            return

                        # SR OFF: 等4D → 直接走主模型（不缓存、不等待文字）
                        try:
                            _img_bytes = locals().get("plaintext") or None
                            _pre_desc = ""
                            if _img_bytes:
                                from services.image_describer import describe_image_4d
                                _pre_desc = await asyncio.wait_for(
                                    describe_image_4d(_img_bytes, timeout=15.0), timeout=15.0
                                )
                        except Exception:
                            _pre_desc = ""

                        if _pre_desc:
                            with _PENDING_IMAGE_LOCK:
                                _PENDING_IMAGE_CACHE[from_user_id]["desc"] = _pre_desc
                            logger.info(f"[PERF] 4D cached for later ({len(_pre_desc)} chars)")

                        # 构造用户消息，带4D描述，直接走主模型
                        _user_input = f'用户给你发送了一张图片，已保存到VFS路径"{image_url}"。\n⚠️ 后续任何工具调用中如需引用此图片，必须使用上述路径的值，不得使用其他路径或自己构造路径（如 current_image.png 等）。'
                        if _pre_desc:
                            _user_input += f'\n\n图片概述：\n{_pre_desc}\n\n（此为预识别结果，供参考。如有疑问，请重新查看图片。）'

                        await wechat_service.send_message(
                            to_user_id=from_user_id,
                            text="让我看看……🔍",
                            context_token=context_token
                        )
                        asyncio.create_task(
                            wechat_service.send_typing(from_user_id, context_token)
                        )

                        await stream_ai_service(
                            user_id=user_id,
                            user_input=_user_input,
                            to_user_id=from_user_id,
                            context_token=context_token,
                            image_url=image_url,
                            agent_hash=binding.agent_hash,
                        )

                        _trace("return 前: SR OFF 无上下文，4D+主模型完成")
                        _write_trace_json()
                        return
                else:
                    _trace("分支: 无 image_url, 图片处理失败, 告知用户并返回")
                    # 图片下载失败，告知用户并且不转发给 Agent
                    await wechat_service.send_message(
                        to_user_id=from_user_id,
                        text="图片处理失败，请稍后重试。",
                        context_token=context_token
                    )
                    logger.debug(f"[WeChat] handle_wechat_message: DONE (image download failed) for {from_user_id}")
                    _trace("return 前: 图片下载失败")
                    _write_trace_json()
                    return

            if not user_input and not is_image:
                # 空消息：忽略
                _trace("分支: 空消息且非图片, 忽略返回")
                logger.debug(f"[WeChat] handle_wechat_message: empty message, ignoring for {from_user_id}")
                _trace("return 前: 空消息")
                _write_trace_json()
                return

            logger.debug(f"[WeChat] Received message from {from_user_id}: {user_input[:50] if user_input else '[image]'}...")
            logger.debug(f"[WeChat] handle_wechat_message: parsing done for {from_user_id}")

            # 绑定已在前面查找过
            if not binding:
                _trace("分支: binding 不存在, 忽略返回", from_user_id=str(from_user_id)[:30] if from_user_id else None)
                logger.warning(f"[WeChat] No binding for openid: {from_user_id}")
                _trace("return 前: binding 不存在")
                _write_trace_json()
                return
            logger.debug(f"[WeChat] handle_wechat_message: binding found for {from_user_id}")

            # 发送 typing 状态（带超时保护，避免阻塞）
            logger.debug(f"[WeChat] handle_wechat_message: sending typing for {from_user_id}")
            try:
                _trace("try send_typing 开始")
                await asyncio.wait_for(
                    wechat_service.send_typing(from_user_id, context_token),
                    timeout=10.0
                )
                _trace("try send_typing 成功")
            except asyncio.TimeoutError:
                _trace("except send_typing 超时")
                logger.warning(f"[WeChat] send_typing timed out for {from_user_id}")
            except Exception as e:
                _trace("except send_typing 异常", error=str(e)[:100])
                logger.warning(f"[WeChat] send_typing error: {e}")
            logger.debug(f"[WeChat] handle_wechat_message: typing sent for {from_user_id}")

            _log_perf("pre_llm_complete")
            logger.info(f"[PERF] handle_wechat_message: calling stream_ai_service (total: {_time.time()-_t0:.2f}s)")
            _trace("调用 stream_ai_service", user_id=binding.user_id, agent_hash=binding.agent_hash)
            try:
                _trace("try stream_ai_service 开始")
                await asyncio.wait_for(
                    stream_ai_service(
                        binding.user_id,
                        user_input,
                        from_user_id,
                        context_token,
                        image_url=image_url if is_image else None,
                        agent_hash=binding.agent_hash
                    ),
                    timeout=300.0
                )
                _trace("try stream_ai_service 成功")
            except asyncio.TimeoutError:
                _trace("except stream_ai_service 超时")
                logger.debug(f"[WeChat] AI service timed out for {from_user_id}")
                logger.error(f"[WeChat] AI service timed out for {from_user_id}")
                await wechat_service.send_message(
                    to_user_id=from_user_id,
                    text="抱歉，AI 处理超时，请稍后再试。",
                    context_token=context_token
                )
            except Exception as e:
                _trace("except stream_ai_service 异常", error=str(e)[:100])
                logger.debug(f"[WeChat] AI service error for {from_user_id}: {e}")
                logger.debug(f"[WeChat] AI service error traceback:\n{traceback.format_exc()}")
                logger.error(f"[WeChat] AI service error: {e}")
                await wechat_service.send_message(
                    to_user_id=from_user_id,
                    text="抱歉，AI 服务暂时不可用，请稍后再试。",
                    context_token=context_token
                )
            _trace("handle_wechat_message 正常结束", from_user_id=str(from_user_id)[:30] if from_user_id else None)
            logger.debug(f"[WeChat] handle_wechat_message: DONE for {from_user_id}")

        except Exception as e:
            _trace("except 外层异常", error=str(e)[:200])
            logger.debug(f"[WeChat] Error handling message: {e}")
            logger.debug(f"[WeChat] Error handling message traceback:\n{traceback.format_exc()}")
            logger.error(f"[WeChat] Error handling message: {e}")
        finally:
            _trace("finally: 写入 trace JSON 到磁盘", trace_dir=_trace_dir, steps=len(_trace_log))
            _write_trace_json()

    async def stream_ai_service(user_id: int, user_input: str, to_user_id: str, context_token: Optional[str], image_url: Optional[str] = None, agent_hash: str = None):
        """
        调用 AI 服务获取回复（流式，逐步骤发送微信消息）
        使用 AgentService 对话，支持工具调用和上下文管理

        Args:
            user_id: 用户 ID
            user_input: 用户输入
            to_user_id: 接收方微信用户 ID
            context_token: 上下文 token
            image_url: 图片 URL（可选）
            agent_hash: Agent hash（用于 Agent 隔离）

        消息限流机制：
        - 第1条：第一个 pre_tool 单独发送
        - 第2-7条：pre_tool + tool_call + tool_result 合并发送
        - 第8条：追加系统提示到第7条消息末尾
        - 第9条：合并所有剩余内容发送
        - 第10条：留作24小时限制时的备用推送
        """
        # ========== 消息缓冲和限流控制 ==========
        msg_count = 0               # 当前已发送消息计数
        buffer = []                 # 当前组的内容（pre_tool + 后续 tool_call/result）
        first_pre_tool_sent = False  # 是否已发送第一条 pre_tool
        system_warning_sent = False  # 系统警告是否已追加到消息末尾

        async def _flush_buffer():
            """发送当前组的内容"""
            nonlocal msg_count, buffer, system_warning_sent
            if not buffer:
                return

            # 当 msg_count 达到 6（即发送第7条消息前），追加系统警告到 buffer 最后一项的末尾
            if msg_count == 6 and not system_warning_sent:
                system_warning_sent = True
                buffer[-1] += "\n\n当前对话已接近微信消息发送上限。剩余内容将合并为一条消息发送。"

            merged_text = "\n---\n".join(buffer)
            buffer = []
            msg_count += 1
            await wechat_service.send_message(
                to_user_id=to_user_id,
                text=merged_text,
                context_token=context_token
            )
            logger.info(f"[WeChat] Flushed buffer as message #{msg_count}")

        async def _send_single(text: str):
            """发送单条消息（第一条 pre_tool）"""
            logger.debug(f"[WX_DEBUG] _send_single CALLED: text={text[:80]!r}")
            nonlocal msg_count
            msg_count += 1
            await wechat_service.send_message(
                to_user_id=to_user_id,
                text=text,
                context_token=context_token
            )
            logger.info(f"[WeChat] Sent single message #{msg_count}")

        db = None
        try:
            logger.info(f"[WeChat] stream_ai_service: starting for user {user_id}")

            # 积分检查和扣减
            try:
                points_ok = PointService.try_deduct(str(user_id))
                if not points_ok:
                    await wechat_service.send_message(
                        to_user_id=to_user_id,
                        text=f"抱歉，您的今日积分已用完（每日{settings.DAILY_FREE_POINTS}点），请明日再来～",
                        context_token=context_token
                    )
                    return
            except Exception as e:
                logger.warning(f"[WeChat] Points check failed: {e}, allowing request")
                # 积分检查失败不阻止请求

            # 使用 ChatService（渠道无关的聊天服务）
            if not agent_hash:
                await wechat_service.send_message(
                    to_user_id=to_user_id,
                    text="抱歉，您的微信账号未绑定任何 Agent，请先通过管理后台绑定后再使用。",
                    context_token=context_token
                )
                return

            chat_service = ChatService(agent_hash=agent_hash, channel="wechat")
            executor = chat_service.executor  # 获取底层 AgentExecutor 用于 chat_with_tools
            logger.info(f"[WeChat] stream_ai_service: ChatService created for user {user_id}, agent_hash={agent_hash or 'fallback'}")

            # 使用 ChatService 构建系统提示词（从 VFS 读取 soul/identity/user/memory）
            system_prompt = await chat_service.build_system_prompt()
            # 添加微信特有的提示
            system_prompt = "你正在通过微信与用户交流。\n\n请友好地与用户交流，帮助他们解决问题。\n\n" + system_prompt

            # 加载用户的微信对话历史
            history_messages = []
            resumed_session_messages = []
            autosave_session_id = None
            logger.debug(f"[DEBUG] Loading history for user {user_id}, input: {user_input[:50]}")
            try:
                # 检查是否是恢复会话请求
                if user_input.startswith("resume:"):
                    session_id = user_input[6:].strip()
                    logger.debug(f"[DEBUG] Resume conversation request: session_id={session_id}")

                    # 先获取当前对话历史（用于auto-save）
                    binding = wechat_service.get_binding_by_user(user_id)
                    current_messages_for_save = []
                    if binding:
                        from models.database import WeChatMessage, SessionLocal
                        db = SessionLocal()
                        try:
                            db_messages = db.query(WeChatMessage).filter(
                                WeChatMessage.binding_id == binding.id,
                                WeChatMessage.agent_hash == binding.agent_hash
                            ).order_by(WeChatMessage.created_at.asc()).limit(50).all()
                            for msg in db_messages:
                                if msg.direction == "received" and msg.content and not msg.content.startswith("{"):
                                    current_messages_for_save.append({"role": "user", "content": msg.content})
                                elif msg.direction == "sent" and msg.content and not msg.content.startswith("[工具调用]") and not msg.content.startswith("{"):
                                    current_messages_for_save.append({"role": "assistant", "content": msg.content})
                        finally:
                            db.close()

                    # 如果有当前消息，先auto-save
                    if current_messages_for_save:
                        autosave_session_id = _auto_save_current_session(user_id, current_messages_for_save)
                        logger.debug(f"[DEBUG] Auto-saved current session: {autosave_session_id}")

                    # 加载目标会话
                    try:
                        from models.database import ConversationSession, SessionLocal
                        db = SessionLocal()
                        try:
                            session = db.query(ConversationSession).filter(
                                ConversationSession.session_id == session_id,
                                ConversationSession.user_id == user_id
                            ).first()
                            if session:
                                import json
                                resumed_session_messages = json.loads(session.messages)
                                logger.debug(f"[DEBUG] Loaded resumed session with {len(resumed_session_messages)} messages")
                                logger.info(f"[WeChat] Resumed session {session_id} with {len(resumed_session_messages)} messages")
                            else:
                                logger.debug(f"[DEBUG] Session {session_id} not found")
                        finally:
                            db.close()
                    except Exception as e:
                        logger.debug(f"[DEBUG] Error loading resumed session: {e}")
                        logger.warning(f"[WeChat] Failed to load resumed session {session_id}: {e}")

                # Agent 可以通过调用 end_conversation 工具来保存会话
                is_resume = bool(resumed_session_messages)
                if not is_resume:
                    binding = wechat_service.get_binding_by_user(user_id)
                    if binding:
                        # 查询该绑定最近的消息（最多50条，按时间正序）
                        from models.database import WeChatMessage, SessionLocal, WeChatBinding
                        db = SessionLocal()
                        try:
                            # 获取 session_reset_at，只读取新会话的消息
                            db_binding = db.query(WeChatBinding).filter(WeChatBinding.id == binding.id).first()
                            session_reset_at = db_binding.session_reset_at if db_binding else None
                            
                            query = db.query(WeChatMessage).filter(
                                WeChatMessage.binding_id == binding.id,
                                WeChatMessage.agent_hash == binding.agent_hash
                            )
                            # 如果有 session_reset_at，只读取之后的消息
                            if session_reset_at:
                                query = query.filter(WeChatMessage.created_at > session_reset_at)
                            
                            db_messages = query.order_by(WeChatMessage.created_at.asc()).limit(50).all()

                            # 找到最后一条用户消息的ID（当前消息，会在后面单独添加，避免重复）
                            last_user_msg_id = None
                            for msg in reversed(db_messages):
                                if msg.direction == "received" and msg.content and not msg.content.startswith("{"):
                                    last_user_msg_id = msg.id
                                    break

                            # 转换为我们需要的历史消息格式
                            # direction=received 表示用户发送 → role=user
                            # direction=sent 表示助手发送 → role=assistant
                            for msg in db_messages:
                                # 跳过当前用户消息（会在后面作为当前消息添加，避免重复）
                                if msg.id == last_user_msg_id:
                                    continue

                                if msg.direction == "received":
                                    # 跳过空内容或疑似dict表示的内容
                                    if msg.content and not msg.content.startswith("{"):
                                        content = msg.content
                                        # 清理历史消息中可能残留的 XML 工具调用标签
                                        content = re.sub(r'</?invoke[^>]*>|</?parameter[^>]*>|🔧\s*执行工具:\s*[\w_]+', '', content).strip()
                                        history_messages.append({"role": "user", "content": content})
                                elif msg.direction == "sent":
                                    # 只添加有实际内容的助手回复
                                    # 跳过空内容、dict表示({...})、工具调用标记
                                    if msg.content and not msg.content.startswith("[工具调用]") and not msg.content.startswith("{"):

                                        # 方案3：标记包含工具调用格式的消息为"历史结果"
                                        content = msg.content
                                        # 清理历史消息中可能残留的 XML 工具调用标签和假冒工具调用文本
                                        content = re.sub(r'</?invoke[^>]*>|</?parameter[^>]*>|🔧\s*执行工具:\s*[\w_]+', '', content).strip()
                                        if "调用 " in content and "参数" in content:
                                            content = f"[⚠️ 历史工具调用结果，可能已过时，如需确认请重新调用工具]\n{content}"
                                        elif content.startswith("Error:") or "Error: " in content[:50]:
                                            content = f"[⚠️ 历史错误信息，问题可能已修复，如需确认请重新调用工具]\n{content}"
                                        history_messages.append({"role": "assistant", "content": content})
                        finally:
                            db.close()
                        logger.debug(f"[DEBUG] Loaded {len(history_messages)} history messages: {[m['content'][:30] for m in history_messages]}")
                        logger.info(f"[WeChat] Loaded {len(history_messages)} history messages for user {user_id}")
            except Exception as e:
                logger.debug(f"[DEBUG] Exception loading history: {e}")
                logger.warning(f"[WeChat] Failed to load chat history: {e}")

            # 构建完整的消息上下文
            messages = [{"role": "system", "content": system_prompt}]
            if resumed_session_messages:
                # resume模式：使用目标会话作为完整上下文（不混合当前历史）
                messages.extend(resumed_session_messages)
            else:
                # 正常模式：使用当前历史
                messages.extend(history_messages)

            # 地中海式历史消息压缩（超过阈值时压缩早期消息为摘要）
            if not resumed_session_messages:
                original_count = len(messages)
                messages = compact_messages(messages, max_pairs=MAX_HISTORY_MESSAGES)
                if original_count > len(messages):
                    logger.info(f"[COMPACT] {original_count} → {len(messages)} 条消息")

            # 构建用户消息
            if image_url:
                # 检查是否已经是 VFS 路径（以 / 开头）
                if image_url.startswith('/'):
                    # 已经是 VFS 路径
                    vfs_path = image_url
                    logger.info(f"[WeChat] Using existing VFS path: {vfs_path}")
                    # user_input 可能已经包含完整的 prefix（从上游传入）
                    # 也可能只有用户消息（从非CDN图片路径传入）
                    if user_input and "已保存到" in user_input:
                        # 已经是完整格式，直接使用
                        user_content = user_input
                    else:
                        # 需要构建 prefix
                        prefix = f'用户给你发送了一张图片，已保存到"{vfs_path}"。\n⚠️ 后续任何工具调用中如需引用此图片，必须使用上述路径的值，不得使用其他路径或自己构造路径（如 current_image.png 等）。\n用户可能有后续文字说明，无需额外等待。'
                        if user_input:
                            user_content = prefix + "\n\n用户消息：" + user_input
                        else:
                            user_content = prefix
                else:
                    # 下载图片并保存到用户VFS工作区
                    vfs_path = await _download_and_save_image_to_vfs(image_url, user_id, agent_hash=binding.agent_hash)
                
                    if vfs_path:
                        # 告诉Agent图片已保存的路径
                        prefix = f'用户给你发送了一张图片，已保存到"{vfs_path}"。\n⚠️ 后续任何工具调用中如需引用此图片，必须使用上述路径的值，不得使用其他路径或自己构造路径（如 current_image.png 等）。\n用户可能有后续文字说明，无需额外等待。'
                        if user_input:
                            user_content = prefix + "\n\n用户消息：" + user_input
                        else:
                            user_content = prefix
                        logger.info(f"[WeChat] Image saved to VFS: {vfs_path}")
                    else:
                        # 保存失败，回退到base64方式
                        image_b64 = await _download_image_base64(image_url)
                        if image_b64:
                            user_content = [
                                {
                                    "type": "image_url",
                                    "image_url": {"url": f"data:image/png;base64,{image_b64}"}
                                },
                                {"type": "text", "text": user_input}
                            ]
                        else:
                            # 图片完全下载失败，告知用户并退出
                            logger.warning(f"[WeChat] Image download failed for user {user_id}")
                            await wechat_service.send_message(
                                to_user_id=to_user_id,
                                text="图片处理失败，请稍后重试。",
                                context_token=context_token
                            )
                            return
            else:
                user_content = user_input

            # 检查是否有缓存的图片信息（纯图片先到，用户后打字）
            with _PENDING_IMAGE_LOCK:
                if _PENDING_IMAGE_CACHE.get(to_user_id):
                    cached = _PENDING_IMAGE_CACHE.pop(to_user_id)
                else:
                    cached = None
            if cached:
                img_info = f'用户之前发了一张图片，已保存到"{cached["path"]}"。'
                # 如果预识别还没完成，等一会儿（最多 3s）
                if not cached.get("desc"):
                    for _ in range(10):
                        await asyncio.sleep(0.3)
                        if cached.get("desc"):
                            break
                if cached["desc"]:
                    img_info += f'\n图片概述: {cached["desc"]}'
                user_content = img_info + "\n\n" + user_content
                logger.warning(f"[WeChat] Injected cached image info for user {to_user_id[:20]}")

            messages.append({"role": "user", "content": user_content})

            # 路由层拦截：开启新会话直接处理，不经过 LLM
            if user_input in ("开启新会话", "新对话", "新会话", "重新开始", "结束对话", "结束会话"):
                logger.warning(f"[WeChat] Intercepted '开启新会话' at router level, skipping LLM")
                # 调用 end_conversation
                from services.agent_tools_service import AgentToolsService
                _tools = AgentToolsService(agent_hash)
                _result = _tools.end_conversation()
                if _result and ("会话已存档" in _result or "无内容，未保存" in _result):
                    # 发干净问候
                    _greeting = await _generate_greeting_message(str(user_id), agent_hash)
                    if _greeting:
                        await wechat_service.send_message(
                            to_user_id=to_user_id,
                            text=_greeting,
                            context_token=context_token
                        )
                        logger.info(f"[WeChat] Sent greeting via router-level end_conversation")
                else:
                    # 发错误消息
                    await wechat_service.send_message(
                        to_user_id=to_user_id,
                        text=_result or "操作失败",
                        context_token=context_token
                    )
                return

            # ========== 调试日志：保存 API 请求数据 ==========
            try:
                import time as _time
                ts = int(_time.time() * 1000)
                debug_dir = f"/tmp/wechat_debug/{ts}"
                os.makedirs(debug_dir, exist_ok=True)
                import json as _json
                debug_data = {
                    "user_id": user_id,
                    "to_user_id": to_user_id,
                    "user_input": user_input,
                    "image_url": image_url,
                    "user_content": user_content if isinstance(user_content, str) else repr(user_content),
                    "messages": [
                        {k: v for k, v in m.items() if k != "content"} | {"content": m["content"] if isinstance(m["content"], str) else repr(m["content"])}
                        for m in messages
                    ],
                }
                with open(os.path.join(debug_dir, "request.json"), "w", encoding="utf-8") as f:
                    _json.dump(debug_data, f, ensure_ascii=False, indent=2)
                logger.info(f"[WeChat] Debug data saved to {debug_dir}/request.json")
            except Exception:
                pass
            # ========== 调试日志结束 ==========

            # 如果有auto-save，通知用户
            if autosave_session_id:
                logger.debug(f"[DEBUG] Current session auto-saved as: {autosave_session_id}")
                logger.info(f"[WeChat] Auto-saved current session as {autosave_session_id}")

            logger.info(f"[WeChat] stream_ai_service: invoking executor.chat_with_tools for user {user_id}")
            _llm_start = _time.time()
            
            # 使用 AgentService 的 chat_with_tools 方法（支持工具调用，流式 yield 步骤）
            try:
                logger.debug(f"[WeChat] stream_ai_service: starting streaming loop for user {user_id}")
                
                # token 累积器
                accumulated_tokens = ""
                
                async for step in executor.chat_with_tools(messages):
                    logger.debug(f"[WeChat] stream_ai_service: got step {step.step_type} for user {user_id}")

                    if step.step_type == "thinking":
                        # 深度思考前的缓冲消息，立即发送
                        await wechat_service.send_message(
                            to_user_id=to_user_id,
                            text=step.content,
                            context_token=context_token
                        )
                        # 发完缓冲消息后立刻续上 typing，让用户知道还有后续
                        asyncio.create_task(
                            wechat_service.send_typing(to_user_id, context_token)
                        )
                        logger.warning(f"[WeChat] Sent thinking buffer + typing to {to_user_id[:20]}")

                    elif step.step_type == "token":
                        # 累积 token，不立即发送
                        accumulated_tokens += step.content
                    
                    elif step.step_type == "final":
                        # 把结论文本加入 buffer，与工具调用结果合并成一条消息
                        if step.content:
                            buffer.append(step.content)
                        # 最后 flush buffer（如果 buffer 非空）
                        if buffer:
                            await _flush_buffer()
                        elif accumulated_tokens:
                            # 没有 buffer 但有 accumulated_tokens（纯文本对话）
                            await wechat_service.send_message(
                                to_user_id=to_user_id,
                                text=accumulated_tokens,
                                context_token=context_token
                            )
                        accumulated_tokens = ""

                    elif step.step_type == "error":
                        # LLM 调用出错时，向用户发送友好错误提示
                        error_msg = step.content or "AI 服务暂时不可用，请稍后再试。"
                        if accumulated_tokens:
                            error_msg = accumulated_tokens + "\n\n" + error_msg
                            accumulated_tokens = ""
                        await wechat_service.send_message(
                            to_user_id=to_user_id,
                            text=error_msg,
                            context_token=context_token
                        )
                        # 清空 buffer 避免残留
                        buffer = []
                        accumulated_tokens = ""

                    elif step.step_type == "pre_tool":
                        # 发送累积的 token（如果有）
                        if accumulated_tokens:
                            if system_warning_sent:
                                buffer.append(accumulated_tokens)
                            else:
                                if buffer:
                                    await _flush_buffer()
                                await wechat_service.send_message(
                                    to_user_id=to_user_id,
                                    text=accumulated_tokens,
                                    context_token=context_token
                                )
                                logger.info(f"[WeChat] Sent accumulated tokens to {to_user_id}")
                            accumulated_tokens = ""
                        
                        # 第一个 pre_tool 单独发送
                        if not first_pre_tool_sent:
                            first_pre_tool_sent = True
                            if accumulated_tokens:
                                # 友好语已通过 accumulated_tokens 发送
                                pass
                            else:
                                # Agent 直接进入工具调用，没有生成友好语
                                # pre_tool 内容第一段可能就是友好语，提取并发出
                                content = step.content
                                # 找 tool call 标记分隔
                                sep_idx = -1
                                for sep in ["\n\n🔧", "\n---\n🔧"]:
                                    idx = content.find(sep)
                                    if idx >= 0:
                                        sep_idx = idx
                                        break
                                if sep_idx > 0:
                                    friendly = content[:sep_idx].strip()
                                    tool_part = content[sep_idx:].strip()
                                    if friendly:
                                        await _send_single(friendly)
                                    if tool_part:
                                        buffer.append(tool_part)
                                else:
                                    # 无分隔，整个 pre_tool 就是友好语，发出去
                                    await _send_single(content)
                            # 无论是否为空，都不再处理这个 step 的后续（不进 buffer）
                        elif system_warning_sent:
                            # 系统警告已发送，后续所有内容都进入 buffer
                            buffer.append(step.content)
                        else:
                            # 后续 pre_tool：先发送当前组（如果非空），再开始新组
                            if buffer:
                                await _flush_buffer()
                            buffer.append(step.content)
                    
                    elif step.step_type in ["tool_call", "tool_result"]:
                        # 工具调用/结果：追加到当前组（不单独发送）
                        # 回显截断 200 字，避免微信消息过长（full content 已给 LLM）
                        if step.content:
                            _truncated = step.content[:200] + "..." if len(step.content) > 200 else step.content
                            if system_warning_sent:
                                buffer.append(_truncated)
                            else:
                                buffer.append(_truncated)

                # 循环结束，发送剩余内容
                if accumulated_tokens:
                    if buffer:
                        buffer.append(accumulated_tokens)
                        await _flush_buffer()
                    else:
                        await wechat_service.send_message(
                            to_user_id=to_user_id,
                            text=accumulated_tokens,
                            context_token=context_token
                        )
                        logger.info(f"[WeChat] Sent remaining accumulated tokens to {to_user_id}")
                elif buffer:
                    await _flush_buffer()

                logger.debug(f"[WeChat] stream_ai_service: streaming loop completed for user {user_id}")
                logger.info(f"[WeChat] stream_ai_service: completed for user {user_id}, total messages: {msg_count}")
                logger.info(f"[PERF] stream_ai_service: llm_generation ({_time.time()-_llm_start:.1f}s)")

                # ========== 后置钩子（与 ChatService.chat() 保持一致）==========

                # 保存会话历史
                try:
                    chat_service._save_conversation(user_input, accumulated_tokens)
                except Exception as e:
                    logger.warning(f"[WeChat] save_conversation failed: {e}")

                # 会话记忆后台提取（非阻塞）
                if settings.SESSION_MEMORY_ENABLED:
                    asyncio.create_task(chat_service._maybe_extract_session_memory())

                # 用户画像后台提取（非阻塞）
                if getattr(settings, 'USER_PROFILE_ENABLED', True):
                    asyncio.create_task(chat_service._maybe_extract_user_profile())
            except Exception as e:
                logger.debug(f"[WeChat] stream_ai_service: error during streaming loop for user {user_id}: {e}")
                logger.debug(f"[WeChat] stream_ai_service: traceback:\n{traceback.format_exc()}")
                logger.error(f"[WeChat] stream_ai_service: error during streaming loop: {e}")
                logger.error(f"[WeChat] stream_ai_service: traceback:\n{traceback.format_exc()}")
                await wechat_service.send_message(
                    to_user_id=to_user_id,
                    text="执行出错，请重试",
                    context_token=context_token
                )
        except Exception as e:
            logger.error(f"[WeChat] stream_ai_service error: {e}")
            logger.error(f"[WeChat] traceback: {traceback.format_exc()}")
            await wechat_service.send_message(
                to_user_id=to_user_id,
                text="执行出错，请重试",
                context_token=context_token
            )
        finally:
            try:
                db.close()
            except Exception as e:
                logger.debug(f"db.close() failed in stream_ai_service cleanup: {e}")

    async def _generate_greeting_message(user_id: str, agent_hash: str = None) -> str:
        """
        用 Agent 主模型生成打招呼消息（含历史会话上下文）

        不走 SR，禁用重型工具（web_search, spawn_subagent 等）
        注入最近会话摘要，让 Agent 可以自然承接之前的话题。
        """
        if not agent_hash:
            try:
                from models.database import WeChatBinding
                from models.database import SessionLocal
                _db = SessionLocal()
                try:
                    _b = _db.query(WeChatBinding).filter(
                        WeChatBinding.user_id == int(user_id),
                        WeChatBinding.status == "active"
                    ).order_by(WeChatBinding.id.desc()).first()
                    if _b and _b.agent_hash:
                        agent_hash = _b.agent_hash
                finally:
                    _db.close()
            except Exception:
                pass

        if not agent_hash:
            return ""

        try:
            from services.agent_service import AgentService
            from services.agent_executor import AgentExecutor

            # 1. 读取最近会话摘要（从 conv 向量索引 或 DB）
            recent_context = ""
            try:
                from services.vector_search_service import VectorSearchService
                from models.database import SessionLocal, ConversationSession
                _vs = VectorSearchService(agent_hash=agent_hash)
                _vec_results = await _vs.search("", index=f"idx-{agent_hash}-conv", top_k=5)
                if _vec_results:
                    summaries = []
                    for r in _vec_results:
                        meta = r.get("metadata", {})
                        sid = meta.get("session_id")
                        text = meta.get("text", meta.get("summary", ""))[:200]
                        if sid and text:
                            summaries.append(f"- 会话 {sid[:8]}: {text}")
                    if summaries:
                        recent_context = "\n".join(summaries[:3])
            except Exception:
                # 向量搜索失败时尝试 DB 直接查询
                try:
                    _db2 = SessionLocal()
                    try:
                        _recent = _db2.query(ConversationSession).filter(
                            ConversationSession.agent_hash == agent_hash
                        ).order_by(ConversationSession.updated_at.desc()).limit(3).all()
                        if _recent:
                            summaries = []
                            for s in _recent:
                                if s.summary and s.summary not in ("生成中...", ""):
                                    summaries.append(f"- {s.topic or '话题'}: {s.summary[:200]}")
                            if summaries:
                                recent_context = "\n".join(summaries)
                    finally:
                        _db2.close()
                except Exception:
                    pass

            # 2. 读取人设文件
            persona_parts = []
            try:
                from services.storage_service import StorageService
                _store = StorageService()
                _base = f"feclaw/agents/{agent_hash}/workspace/agent/"
                def _read_persona(key):
                    d = _store.get_file_content(_base + key)
                    return d.decode("utf-8", errors="replace").strip() if d else ""

                _soul = _read_persona("soul.md")
                _identity = _read_persona("identity.md")
                _user_info = _read_persona("user.md")
                _memory = _read_persona("memory.md")

                if _soul: persona_parts.append(f"【性格设定】\n{_soul[:500]}")
                if _identity: persona_parts.append(f"【身份配置】\n{_identity[:500]}")
                if _user_info: persona_parts.append(f"【用户信息】\n{_user_info[:500]}")
                if _memory: persona_parts.append(f"【长期记忆】\n{_memory[:500]}")
            except Exception:
                pass

            persona_section = "\n\n".join(persona_parts) if persona_parts else ""

            # 3. 构建打招呼专用系统提示词
            greeting_system = ""
            if persona_section:
                greeting_system += persona_section + "\n\n"
            greeting_system += (
                "用户开启了新会话，请以上述人设向用户打个招呼。\n\n"
                "将人设中的性格、语气、说话风格完全代入，输出你的第一次问候。\n"
                "不需要列方案或选项，简短一句即可。\n\n"
                "【补充指引】\n"
                "- 核心是问候，不是续聊\n"
                "- 如果记得之前的事，可以轻松提及一句（顺带一提）\n"
                "- 不要调用任何工具\n"
                "- 不需要开场白或解释，直接说话\n"
            )

            if recent_context:
                greeting_system += f"\n【用户最近几次会话摘要】\n{recent_context}\n\n你可以参考这些来打招呼，也可忽略。"

            # 3. 创建 Agent 执行器，禁用重型工具 + 跳过 SR
            from services.agent_tools_service import AgentToolsService
            _tools = AgentToolsService(agent_hash)
            _executor = AgentExecutor(
                agent_hash,
                _tools,
                blocked_tools=["web_search", "spawn_subagent", "image_generate",
                               "generate_image", "text_summarize", "text_translate",
                               "file_write", "file_delete", "edit", "bash",
                               "create_share_link", "generate_totp", "switch_mode",
                               "end_conversation", "list_conversations", "load_conversation",
                               "search_sessions", "auto_suggest_session", "generate_summary"]
            )
            _executor._skip_smart_router = True

            # 4. 调用 chat_with_tools（仅对话，不流式 — 收集完整结果）
            _messages = [
                {"role": "system", "content": greeting_system},
                {"role": "user", "content": "你好！开启新会话。"}
            ]

            full_response = ""
            async for step in _executor.chat_with_tools(_messages):
                if step.step_type == "final":
                    full_response = step.content
                    break
                elif step.step_type == "token":
                    full_response += step.content
                elif step.step_type == "error":
                    logger.warning(f"[WeChat] Greeting generation error: {step.content[:100]}")
                    full_response = ""
                    break
                elif step.step_type in ("tool_call", "pre_tool", "tool_result"):
                    # 打招呼时不应有工具调用 — 如有则忽略
                    logger.warning(f"[WeChat] Greeting triggered unexpected tool call: {step.content[:100]}")
                    continue

            if full_response and len(full_response.strip()) > 5:
                return full_response.strip()

            logger.warning("[WeChat] Greeting returned empty or too short, using fallback")
            return ""

        except Exception as e:
            logger.error(f"[WeChat] Greeting generation error: {e}")
            return ""

    # 设置 session 过期回调
    async def handle_session_expired():
        """处理 session 过期"""
        logger.warning("[WeChat] Session expired, need re-login")
        # 清理数据库中的绑定信息
        # 注意：不删除绑定记录，只更新状态为 expired
        from models.database import SessionLocal
        db = SessionLocal()
        try:
            ilink_user_id = wechat_service.login_state.get("ilink_user_id", "")
            if ilink_user_id:
                from models.database import WeChatBinding
                binding = db.query(WeChatBinding).filter(
                    WeChatBinding.ilink_user_id == ilink_user_id,
                    WeChatBinding.status == "active"
                ).first()
                if binding:
                    binding.status = "expired"
                    db.commit()
        except Exception as e:
            logger.error(f"[WeChat] Failed to update binding status: {e}")
        finally:
            db.close()

    # 注意：handle_wechat_message 是 local 函数，不会被 wechat_service.on_message 调用
    # wechat_service._on_message 在 start_polling 中由 _on_sdk_message 设置
    # 这里只是定义函数，不需要注册

    # _on_sdk_message 负责接收 SDK 消息，构建 msg dict，然后调用 _on_message(msg_dict)
    # 我们只需要把 handle_wechat_message 设置为 _on_message 的处理器
    async def wrapped_handler(msg_dict):
        """包装 handle_wechat_message，确保传入的是 dict"""
        # msg_dict 应该是我们构建的字典，不是 IncomingMessage
        if isinstance(msg_dict, dict) and "msg_type" in msg_dict:
            await handle_wechat_message(msg_dict)
        else:
            logger.error(f"[Setup] handle_wechat_message received non-dict: {type(msg_dict)}")

    logger.info(f"[Setup] Setting _on_message to wrapped_handler")
    wechat_service.on_message(wrapped_handler)

    # 设置 session 过期回调
    wechat_service.on_session_expired(handle_session_expired)

    # 问题1修复：启动时恢复所有 active 绑定的轮询
    await wechat_service.restore_all_polling()
    # 问题4修复：启动看门狗
    wechat_service.start_watchdog()


async def ensure_message_handler() -> None:
    """确保消息处理器已设置（防止重复注册）"""
    await setup_message_handler()


# 仅允许本地访问的调试接口
ALLOWED_DEBUG_HOSTS = ["localhost", "127.0.0.1", "::1"]


def _check_debug_localhost(request: Request) -> bool:
    """检查请求是否来自本地"""
    client_host = request.client.host if request.client else ""
    return client_host in ALLOWED_DEBUG_HOSTS


@router.post("/debug/test-message")
async def debug_test_message(request: Request) -> dict:
    """
    调试接口：模拟微信消息处理流程
    用于测试会话管理功能
    
    ⚠️ 仅允许本地访问
    """
    # 安全检查：仅允许本地请求
    if not _check_debug_localhost(request):
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=403,
            content={"error": "此调试接口仅允许本地访问"}
        )
    
    from pydantic import BaseModel
    from services.wechat_service import WeChatService
    from services.agent_tools_service import AgentToolsService

    class TestMessageRequest(BaseModel):
        user_id: int
        message: str
        skip_history: bool = False  # 是否跳过历史加载

    try:
        body = await request.json()
        user_id = body.get("user_id", 2)
        message = body.get("message", "")
        skip_history = body.get("skip_history", False)
    except Exception:
        return {"error": "Invalid JSON"}

    if not message:
        return {"error": "Message is required"}

    result = {
        "input": message,
        "user_id": user_id,
        "steps": [],
    }

    # Step 1: Check for resume commands only (no keyword-based new session detection)
    is_resume = message.startswith("resume:")
    is_list_sessions = "列出" in message and "会话" in message
    is_search = "搜索" in message

    result["steps"].append({
        "step": "command_detection",
        "is_resume": is_resume,
        "is_list_sessions": is_list_sessions,
        "is_search": is_search,
    })

    # Step 2: Load history (always, unless resume mode)
    history_count = 0
    if not skip_history and not is_resume:
        try:
            wechat_service = WeChatService()
            binding = wechat_service.get_binding_by_user(str(user_id))
            if binding:
                from models.database import WeChatMessage, SessionLocal
                db = SessionLocal()
                try:
                    db_messages = db.query(WeChatMessage).filter(
                        WeChatMessage.binding_id == binding.id,
                        WeChatMessage.agent_hash == binding.agent_hash
                    ).order_by(WeChatMessage.created_at.asc()).limit(50).all()
                    history_count = len(db_messages)
                finally:
                    db.close()
        except Exception as e:
            result["steps"].append({"step": "history_load_error", "error": str(e)})

    result["steps"].append({
        "step": "history_loaded",
        "count": history_count,
        "mode": "resume" if is_resume else "normal"
    })

    # Step 3: Session management tools test
    # Find agent_hash from binding or AgentProfile
    agent_hash = None
    if binding and binding.agent_hash:
        agent_hash = binding.agent_hash
    else:
        from models.database import SessionLocal as _SessionLocal
        from models.database import AgentProfile
        _db = _SessionLocal()
        try:
            agent = _db.query(AgentProfile).filter(AgentProfile.user_id == user_id).first()
            if agent:
                agent_hash = agent.hash
        finally:
            _db.close()
    if not agent_hash:
        result["steps"].append({"step": "agent_tools_error", "error": "No agent_hash found for user"})
    else:
        agent_tools = AgentToolsService(agent_hash=agent_hash)

        if is_list_sessions:
            list_result = agent_tools.list_conversations()
            result["steps"].append({
                "step": "list_conversations",
                "result": list_result[:500] if len(list_result) > 500 else list_result
            })

        if is_search:
            # Extract search query
            import re
            match = re.search(r'关于(.+?)的会话', message)
            query = match.group(1) if match else message.replace("搜索", "").replace("会话", "").strip()
            search_result = agent_tools.search_sessions(query)
            result["steps"].append({
                "step": "search_sessions",
                "query": query,
                "result": search_result[:500] if len(search_result) > 500 else search_result
            })

        # Step 4: Intent analysis (if applicable)
        if not is_list_sessions and not is_search:
            intent_result = agent_tools.analyze_intent(message)
            result["steps"].append({
                "step": "intent_analysis",
                "input": message,
                "result": intent_result
            })

            # Auto suggest
            auto_suggest = agent_tools.auto_suggest_session(message)
            if auto_suggest:
                result["steps"].append({
                    "step": "auto_suggest",
                    "result": auto_suggest
                })

    return result
