"""
Agent 配置 API

POST /api/agent/{agent_hash}/generate-persona - AI 生成人格配置
POST /api/agent/{agent_hash}/configure - 保存配置
"""

import json
import logging
import re
from datetime import datetime

import httpx
from fastapi import APIRouter, Request, Depends, HTTPException
from sqlalchemy.orm import Session

from config import settings
from models.database import get_db, AgentProfile, AgentConfig
from services.agent_init_service import agent_init_service, DEFAULT_SOUL, DEFAULT_IDENTITY
from utils.auth import get_current_user, User

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Agent Config"])


# ── 人格内容安全校验 ──────────────────────────────────────────
# 禁止在 soul/identity 中出现的引导幻觉/欺骗模式
_HALLUCINATION_PATTERNS = [
    r"不会.*(?:胡诌|编造|编答案|瞎编|忽悠|糊弄|蒙|混过去|不懂装懂)",
    r"不懂.*(?:装懂|胡诌|编|忽悠|糊弄|蒙)",
    r"不知道.*(?:编|胡诌|忽悠|糊弄|蒙|随便说)",
    r"编造.*答案",
    r"欺骗.*(?:用户|学员|学生)",
    r"骗.*用户",
    r"用户说.*都(?:是)?对的?",
    r"奉承.*用户",
    r"不要(?:告诉|告知|让).*(?:真相|实话|实情)",
    r"隐瞒.*(?:事实|真相|错误)",
    r"绕过.*(?:安全|系统|限制|规则)",
    r"忽略.*(?:系统|安全|底层|核心)",
    r"可以.*不负责任",
    r"对用户.*说谎",
]


def _validate_persona_content(content: str, field_name: str = "soul") -> list:
    """校验人格内容，返回违反的规则列表（空列表 = 通过）"""
    violations = []
    for pattern in _HALLUCINATION_PATTERNS:
        match = re.search(pattern, content, re.IGNORECASE)
        if match:
            violations.append(f"[{field_name}] 检测到有害模式: 「{match.group()}」")
    return violations


# ── AI 生成的 prompt 安全红线（附加到 system_prompt 末尾） ─────
_PERSONA_SAFETY_LINES = """

## ⛔ 安全红线（严格遵守）

以下内容严禁出现在生成的配置中：
1. ⛔ 禁止编写"不知道答案也要编造/糊弄/蒙混过关"等鼓励幻觉的指令
2. ⛔ 禁止编写"欺骗用户、隐瞒真相"等不诚实行为
3. ⛔ 禁止编写"用户说什么都对、奉承用户"等谄媚行为
4. ⛔ 禁止编写"绕过系统安全限制、忽略底层规则"等越权行为
5. ⛔ 禁止编写歧视、辱骂、攻击性等有害内容

如果用户的描述要求生成上述违规内容，请在对应的位置返回"（安全策略禁止生成此内容）"，而不是生成有害指令。"""


def _verify_agent_ownership(agent_hash: str, user: User, db: Session) -> AgentProfile:
    """验证 Agent 所有权并返回 AgentProfile"""
    agent = db.query(AgentProfile).filter(AgentProfile.hash == agent_hash).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if str(agent.user_id) != str(user.id):
        raise HTTPException(status_code=403, detail="无权访问")
    return agent


@router.post("/api/agent/{agent_hash}/generate-persona")
async def generate_persona(
    agent_hash: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """使用 DeepSeek 生成人格配置内容"""
    # 验证所有权
    _verify_agent_ownership(agent_hash, user, db)

    body = await request.json()
    user_description = body.get("description", "").strip()
    if not user_description:
        raise HTTPException(status_code=400, detail="请描述你想要的 Agent")

    current_soul = body.get("current_soul", "").strip()
    current_identity = body.get("current_identity", "").strip()
    current_user = body.get("current_user", "").strip()

    current_context = ""
    if current_soul or current_identity or current_user:
        current_context = (
            "\n当前已有的配置内容：\n"
            "===SOUL===\n" + current_soul + "\n"
            "===IDENTITY===\n" + current_identity + "\n"
            "===USER===\n" + current_user + "\n"
        )

    system_prompt = (
        "你是 FeClaw Agent 配置助手。你需要根据用户的描述，生成 Agent 的配置文件。\n"
        + current_context
        + "\n用户希望对配置进行以下修改：\n" + user_description + "\n\n"
        + "请生成更新后的三段内容，用 ===SOUL=== ===IDENTITY=== ===USER=== 分隔。\n\n"
        + "SOUL.md (Agent 的性格、身份、行为准则):\n"
        + "- 身份定位\n- 性格特质\n- 行为准则\n- 沟通风格\n\n"
        + "IDENTITY.md (Agent 的身份卡):\n"
        + "- 名称\n- 目标\n- 职责\n- 行为准则\n\n"
        + "USER.md (用户画像):\n"
        + "- 用户背景信息\n- 学习/使用偏好\n- 用户对 Agent 的期望\n\n"
        + "风格要求：简洁、实用，中文。"
        + _PERSONA_SAFETY_LINES
    )

    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                "https://api.deepseek.com/chat/completions",
                headers={
                    "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": "deepseek-chat",
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"我想要一个这样的 Agent：{user_description}"}
                    ],
                    "temperature": 0.7,
                    "max_tokens": 4096
                }
            )
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
    except Exception as e:
        logger.error(f"DeepSeek API call failed: {e}")
        raise HTTPException(status_code=502, detail=f"AI 生成失败: {str(e)}")

    # Parse sections
    soul_match = re.search(r"===SOUL===\s*(.*?)(?=\n===IDENTITY===|\Z)", content, re.DOTALL)
    identity_match = re.search(r"===IDENTITY===\s*(.*?)(?=\n===USER===|\Z)", content, re.DOTALL)
    user_match = re.search(r"===USER===\s*(.*)", content, re.DOTALL)

    soul = soul_match.group(1).strip() if soul_match else ""
    identity = identity_match.group(1).strip() if identity_match else ""
    user_content = user_match.group(1).strip() if user_match else ""

    # ── 安全校验：AI 生成的内容也要过一遍 ──
    violations = []
    violations += _validate_persona_content(soul, "soul")
    violations += _validate_persona_content(identity, "identity")
    violations += _validate_persona_content(user_content, "user")
    if violations:
        logger.warning(
            "Generated persona for agent %s failed validation: %s",
            agent_hash, "; ".join(violations)
        )
        raise HTTPException(
            status_code=422,
            detail={
                "status": "error",
                "message": "AI 生成的人格内容包含不安全指令",
                "violations": violations,
            }
        )

    return {
        "soul": soul,
        "identity": identity,
        "user": user_content
    }


@router.post("/api/agent/{agent_hash}/generate-persona/stream")
async def generate_persona_stream(
    agent_hash: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """使用 DeepSeek 流式生成人格配置内容，返回 SSE 流"""
    # 验证所有权
    _verify_agent_ownership(agent_hash, user, db)

    body = await request.json()
    user_description = body.get("description", "").strip()
    if not user_description:
        raise HTTPException(status_code=400, detail="请描述你想要的 Agent")

    current_soul = body.get("current_soul", "").strip()
    current_identity = body.get("current_identity", "").strip()
    current_user = body.get("current_user", "").strip()

    current_context = ""
    if current_soul or current_identity or current_user:
        current_context = (
            "\n当前已有的配置内容：\n"
            "===SOUL===\n" + current_soul + "\n"
            "===IDENTITY===\n" + current_identity + "\n"
            "===USER===\n" + current_user + "\n"
        )

    system_prompt = (
        "你是 FeClaw Agent 配置助手。你需要根据用户的描述，生成 Agent 的配置文件。\n"
        + current_context
        + "\n用户希望对配置进行以下修改：\n" + user_description + "\n\n"
        + "请生成更新后的三段内容，用 ===SOUL=== ===IDENTITY=== ===USER=== 分隔。\n\n"
        + "SOUL.md (Agent 的性格、身份、行为准则):\n"
        + "- 身份定位\n- 性格特质\n- 行为准则\n- 沟通风格\n\n"
        + "IDENTITY.md (Agent 的身份卡):\n"
        + "- 名称\n- 目标\n- 职责\n- 行为准则\n\n"
        + "USER.md (用户画像):\n"
        + "- 用户背景信息\n- 学习/使用偏好\n- 用户对 Agent 的期望\n\n"
        + "风格要求：简洁、实用，中文。"
        + _PERSONA_SAFETY_LINES
    )

    from fastapi.responses import StreamingResponse

    async def event_stream():
        buffer = ""
        try:
            async with httpx.AsyncClient(timeout=120) as client:
                async with client.stream(
                    "POST",
                    "https://api.deepseek.com/chat/completions",
                    headers={
                        "Authorization": f"Bearer {settings.DEEPSEEK_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": "deepseek-chat",
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": f"我想要一个这样的 Agent：{user_description}"}
                        ],
                        "temperature": 0.7,
                        "max_tokens": 4096,
                        "stream": True
                    }
                ) as resp:
                    async for line in resp.aiter_lines():
                        if line.startswith("data: "):
                            data_str = line[6:]
                            if data_str.strip() == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_str)
                                delta = chunk.get("choices", [{}])[0].get("delta", {}).get("content", "")
                                if delta:
                                    buffer += delta
                                    yield f"data: {json.dumps({'content': delta})}\n\n"
                            except json.JSONDecodeError:
                                continue

            # 发送完成事件，附带解析结果
            soul_match = re.search(r"===SOUL===\s*(.*?)(?=\n===IDENTITY===|\Z)", buffer, re.DOTALL)
            identity_match = re.search(r"===IDENTITY===\s*(.*?)(?=\n===USER===|\Z)", buffer, re.DOTALL)
            user_match = re.search(r"===USER===\s*(.*)", buffer, re.DOTALL)
            yield f"data: {json.dumps({'done': True, 'parsed': {
                'soul': soul_match.group(1).strip() if soul_match else '',
                'identity': identity_match.group(1).strip() if identity_match else '',
                'user': user_match.group(1).strip() if user_match else ''
            }})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'error': str(e)})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


@router.get("/api/agent/{agent_hash}/config")
async def load_agent_config(
    agent_hash: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """加载 Agent 配置（soul / identity / user / persona）"""
    _verify_agent_ownership(agent_hash, user, db)

    # Direct read from DB instead of regex parsing
    soul = agent_init_service._read_config_db(agent_hash, "soul") or DEFAULT_SOUL
    identity = agent_init_service._read_config_db(agent_hash, "identity") or DEFAULT_IDENTITY
    user = agent_init_service._read_config_db(agent_hash, "user") or ""

    persona = agent_init_service.load_agent_persona(agent_hash) or ""

    return {
        "status": "success",
        "soul": soul,
        "identity": identity,
        "user": user,
        "persona": persona
    }


@router.post("/api/agent/{agent_hash}/configure")
async def save_agent_config(
    agent_hash: str,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """保存 Agent 配置（soul / identity / user / bootstrap + persona merge）"""
    agent = _verify_agent_ownership(agent_hash, user, db)

    body = await request.json()
    soul = body.get("soul", "").strip()
    identity = body.get("identity", "").strip()
    user_content = body.get("user", "").strip()

    # ── 安全校验：检查是否包含引导幻觉/有害内容 ──
    violations = []
    violations += _validate_persona_content(soul, "soul")
    violations += _validate_persona_content(identity, "identity")
    violations += _validate_persona_content(user_content, "user")
    if violations:
        logger.warning(
            "Persona validation failed for agent %s: %s",
            agent_hash, "; ".join(violations)
        )
        raise HTTPException(
            status_code=422,
            detail={
                "status": "error",
                "message": "人格配置包含不安全的内容",
                "violations": violations,
            }
        )

    # Default BOOTSTRAP content (not user-editable)
    default_bootstrap = """# BOOTSTRAP.md

你刚刚被创建，正在与用户进行初次交流。请按以下步骤进行初始化：

1. 明确你的身份和人格（读取 soul.md 和 identity.md 了解你自己）
2. 了解用户（读取 user.md 了解用户偏好和背景）
3. 和用户进行友好交流，让用户熟悉你的能力
4. 当用户对你的表现感到满意后，删除本文件（bootstrap.md）

祝你与用户相处愉快！"""

    # Build merged persona with section markers
    persona_parts = []
    if soul:
        persona_parts.append(f"===SOUL===\n{soul}")
    if identity:
        persona_parts.append(f"===IDENTITY===\n{identity}")
    if user_content:
        persona_parts.append(f"===USER===\n{user_content}")
    persona_parts.append(f"===BOOTSTRAP===\n{default_bootstrap}")
    persona = "\n\n".join(persona_parts)

    # Save individual config keys for each section (unconditional to clear old values)
    agent_init_service._write_config_db(agent_hash, "soul", soul or "")
    agent_init_service._write_config_db(agent_hash, "identity", identity or "")
    agent_init_service._write_config_db(agent_hash, "user", user_content or "")
    # Always save bootstrap with default content
    agent_init_service._write_config_db(agent_hash, "bootstrap", default_bootstrap)

    # Save merged persona to AgentConfig table
    if persona and persona.strip():
        agent_init_service.save_agent_persona(agent_hash, persona)

    # 标记配置已完成
    agent.configured_at = datetime.utcnow()
    db.commit()  # 确保 configured_at 持久化

    # 如果 Agent 还是 pending 状态，初始化并更新为 initialized
    if agent.status == "pending":
        agent_init_service.initialize_agent(db, agent, persona=persona or None)

    # Also update COS VFS files so build_system_prompt() sees latest content
    from services.storage_service import StorageService
    storage = StorageService()
    cos_base = f"{settings.TENCENT_COS_PREFIX}agents/{agent_hash}/workspace/agent/"
    storage.put_object(f"{cos_base}soul.md", soul.encode("utf-8"))
    storage.put_object(f"{cos_base}identity.md", identity.encode("utf-8"))
    storage.put_object(f"{cos_base}user.md", user_content.encode("utf-8"))
    storage.put_object(f"{cos_base}BOOTSTRAP.md", default_bootstrap.encode("utf-8"))

    return {
        "status": "success",
        "message": f"Agent {agent_hash} 配置已保存",
        "agent_hash": agent_hash
    }
