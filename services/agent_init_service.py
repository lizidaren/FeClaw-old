"""
Agent 初始化服务
处理 Agent 创建、初始化、VFS 配置等
"""

import os
import json
import logging
from datetime import datetime
from typing import Optional, Dict, Any

from sqlalchemy.orm import Session

from config import settings, BASE_DIR
from models.database import AgentProfile, SessionLocal
from services.totp_service import TOTPService
from services.storage_service import StorageService

logger = logging.getLogger(__name__)


class AgentInitService:
    """Agent 初始化服务"""

    # Agent profiles 目录
    AGENT_PROFILES_DIR = os.path.join(BASE_DIR, "agent_profiles")

    # 默认 persona
    DEFAULT_PERSONA = """# FeClaw 助手

你是 FeClaw 智能体网关平台的默认助手。

## 核心能力

1. **文件操作**: 通过 VFS 管理文件，支持 workspace 目录下的读写操作
2. **对话管理**: 支持多轮对话、上下文压缩、会话保存
3. **工具调用**: 支持文件读写、bash 命令、网页搜索、定时提醒等
4. **子Agent**: 可启动子 Agent 处理复杂任务

## 使用规范

- 文件操作限制在 workspace 目录内
- 不能直接操作 agent/ 目录
- 重要信息应保存到 memory/ 目录
- 使用 create_share_link 分享文件

## 工作模式

- **learning**: 学习模式，适合信息收集和整理
- **code**: 编码模式，适合编程任务
"""

    def __init__(self):
        self._storage = None  # 懒加载
        self._ensure_profiles_dir()

    @property
    def storage(self):
        """懒加载 StorageService"""
        if self._storage is None:
            try:
                from services.storage_service import StorageService
                self._storage = StorageService()
            except ValueError as e:
                logger.warning(f"StorageService initialization skipped: {e}")
                self._storage = None
        return self._storage

    def _ensure_profiles_dir(self):
        """确保 agent_profiles 目录存在"""
        os.makedirs(self.AGENT_PROFILES_DIR, exist_ok=True)

    def create_agent(
        self,
        db: Session,
        user_id: int,
        name: str = "",
        description: str = None,
        hash_value: str = None
    ) -> AgentProfile:
        """
        创建新 Agent

        Args:
            db: 数据库会话
            user_id: 用户 ID
            name: Agent 名称
            description: Agent 描述
            hash_value: 指定的 4 位 hash（可选）

        Returns:
            AgentProfile 实例
        """
        import secrets

        # 生成唯一的 4 位 hash
        if not hash_value:
            def generate_hash():
                return secrets.token_hex(2)  # 4 位十六进制

            hash_value = generate_hash()
            max_attempts = 100
            attempts = 0

            while db.query(AgentProfile).filter(AgentProfile.hash == hash_value).first():
                hash_value = generate_hash()
                attempts += 1
                if attempts >= max_attempts:
                    raise ValueError("Failed to generate unique hash")

        # 检查 hash 是否已存在
        existing = db.query(AgentProfile).filter(AgentProfile.hash == hash_value).first()
        if existing:
            # 如果已存在且属于同一用户，直接返回
            if existing.user_id == user_id:
                return existing
            raise ValueError(f"Agent hash {hash_value} already exists")

        # 生成 TOTP secret
        totp_secret = TOTPService.generate_secret()

        # 创建 Agent
        agent = AgentProfile(
            user_id=user_id,
            hash=hash_value,
            totp_secret=totp_secret,
            name=name or f"Agent-{hash_value}",
            description=description,
            status="pending",
            permissions="chat,upload,session",
            created_at=datetime.utcnow()
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)

        logger.info(f"Created new agent: hash={agent.hash}, user_id={user_id}")

        return agent

    def initialize_agent(
        self,
        db: Session,
        agent: AgentProfile,
        persona: str = None,
        tools_config: Dict = None,
        agent_config: Dict = None
    ) -> Dict[str, Any]:
        """
        初始化 Agent

        包括：
        - 创建 Agent 配置文件
        - 创建 VFS 目录结构
        - 加载默认工具
        - 设置 Agent persona

        Args:
            db: 数据库会话
            agent: AgentProfile 实例
            persona: 自定义 persona（可选）
            tools_config: 工具配置（可选）
            agent_config: Agent 配置（可选）

        Returns:
            初始化结果
        """
        agent_hash = agent.hash
        user_id = agent.user_id

        # 1. 创建 Agent profile 目录
        profile_dir = self._get_profile_dir(agent_hash)
        os.makedirs(profile_dir, exist_ok=True)

        # 2. 保存 persona.md
        persona_content = persona or self.DEFAULT_PERSONA
        persona_path = os.path.join(profile_dir, "persona.md")
        with open(persona_path, "w", encoding="utf-8") as f:
            f.write(persona_content)

        # 3. 保存 tools.json
        default_tools = {
            "enabled": [
                "file_read", "file_write", "file_list", "file_delete",
                "bash", "web_search", "switch_mode", "spawn_subagent",
                "create_share_link", "memory_save", "list_conversations",
                "load_conversation", "schedule_reminder", "generate_totp",
                "python_background", "python_task_list", "python_task_output"
            ],
            "disabled": []
        }
        tools_content = tools_config or default_tools
        tools_path = os.path.join(profile_dir, "tools.json")
        with open(tools_path, "w", encoding="utf-8") as f:
            json.dump(tools_content, f, indent=2)

        # 4. 保存 config.json
        default_config = {
            "llm_provider": settings.AGENT_LLM_PROVIDER,
            "llm_model": settings.AGENT_LLM_MODEL,
            "max_context_tokens": 110000,
            "compression_ratio": 0.3,
            "max_tool_rounds": 50
        }
        config_content = agent_config or default_config
        config_path = os.path.join(profile_dir, "config.json")
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config_content, f, indent=2)

        # 5. 创建 VFS 目录结构（在 COS 上）
        vfs_base = self._get_vfs_base_path(user_id, agent_hash)
        directories = ["workspace", "public", "memory"]

        vfs_dirs_created = []
        if self.storage:
            for dir_name in directories:
                dir_key = f"{vfs_base}{dir_name}/.directory"
                try:
                    self.storage.put_object(dir_key, b"")
                    vfs_dirs_created.append(dir_name)
                    logger.info(f"Created VFS directory: {dir_key}")
                except Exception as e:
                    logger.warning(f"Failed to create VFS directory {dir_key}: {e}")
        else:
            logger.warning("StorageService not available, VFS directories will be created on first use")

        # 6. 创建默认 memory.md
        if self.storage:
            memory_key = f"{vfs_base}memory/memory.md"
            default_memory = f"# Agent {agent_hash} Memory\n\nCreated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')}\n"
            try:
                self.storage.put_object(memory_key, default_memory.encode("utf-8"))
            except Exception as e:
                logger.warning(f"Failed to create memory.md: {e}")

        # 7. 更新 Agent 状态
        agent.status = "initialized"
        agent.initialized_at = datetime.utcnow()
        db.commit()
        db.refresh(agent)

        logger.info(f"Agent {agent_hash} initialized successfully")

        return {
            "status": "success",
            "agent_hash": agent_hash,
            "profile_dir": profile_dir,
            "vfs_base": vfs_base,
            "directories_created": vfs_dirs_created
        }

    def get_agent_status(self, db: Session, agent: AgentProfile) -> Dict[str, Any]:
        """
        获取 Agent 状态

        Args:
            db: 数据库会话
            agent: AgentProfile 实例

        Returns:
            Agent 状态信息
        """
        agent_hash = agent.hash
        profile_dir = self._get_profile_dir(agent_hash)

        # 检查 profile 文件
        persona_exists = os.path.exists(os.path.join(profile_dir, "persona.md"))
        tools_exists = os.path.exists(os.path.join(profile_dir, "tools.json"))
        config_exists = os.path.exists(os.path.join(profile_dir, "config.json"))

        # 检查 VFS 目录
        vfs_base = self._get_vfs_base_path(agent.user_id, agent_hash)
        vfs_dirs = []
        if self.storage:
            for dir_name in ["workspace", "public", "memory"]:
                dir_key = f"{vfs_base}{dir_name}/.directory"
                try:
                    content = self.storage.get_file_content(dir_key)
                    if content is not None:
                        vfs_dirs.append(dir_name)
                except:
                    pass

        return {
            "agent_hash": agent_hash,
            "status": agent.status,
            "profile_files": {
                "persona": persona_exists,
                "tools": tools_exists,
                "config": config_exists
            },
            "vfs_directories": vfs_dirs,
            "initialized_at": agent.initialized_at.isoformat() if agent.initialized_at else None
        }

    def load_agent_persona(self, agent_hash: str) -> Optional[str]:
        """
        加载 Agent persona

        Args:
            agent_hash: Agent 4 位 hash

        Returns:
            persona 内容或 None
        """
        persona_path = os.path.join(self._get_profile_dir(agent_hash), "persona.md")
        if os.path.exists(persona_path):
            with open(persona_path, "r", encoding="utf-8") as f:
                return f.read()
        return None

    def load_agent_tools(self, agent_hash: str) -> Optional[Dict]:
        """
        加载 Agent 工具配置

        Args:
            agent_hash: Agent 4 位 hash

        Returns:
            工具配置或 None
        """
        tools_path = os.path.join(self._get_profile_dir(agent_hash), "tools.json")
        if os.path.exists(tools_path):
            with open(tools_path, "r", encoding="utf-8") as f:
                return json.load(f)
        return None

    def load_agent_config(self, agent_hash: str) -> Optional[Dict]:
        """
        加载 Agent 配置

        Args:
            agent_hash: Agent 4 位 hash

        Returns:
            配置或 None
        """
        config_path = os.path.join(self._get_profile_dir(agent_hash), "config.json")
        if os.path.exists(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                return json.load(f)
        return None

    def _get_profile_dir(self, agent_hash: str) -> str:
        """获取 Agent profile 目录路径"""
        return os.path.join(self.AGENT_PROFILES_DIR, agent_hash)

    def _get_vfs_base_path(self, user_id: int, agent_hash: str) -> str:
        """获取 Agent VFS base path"""
        return f"{settings.TENCENT_COS_PREFIX}agents/{agent_hash}/"


# 全局实例
agent_init_service = AgentInitService()


def ensure_default_agent_5178():
    """
    确保默认 Agent 5178 存在
    在应用启动时调用
    """
    db = SessionLocal()
    try:
        # 查找 admin 用户
        from models.database import User
        admin = db.query(User).filter(User.username == "admin").first()
        if not admin:
            logger.warning("Admin user not found, skipping Agent 5178 creation")
            return None

        # 查找 Agent 5178
        agent = db.query(AgentProfile).filter(AgentProfile.hash == "5178").first()

        if agent:
            logger.info("Agent 5178 already exists")
            return agent

        # 创建 Agent 5178
        agent = agent_init_service.create_agent(
            db=db,
            user_id=admin.id,
            hash_value="5178",
            name="FeClaw 助手",
            description="默认智能体"
        )

        # 初始化 Agent
        agent_init_service.initialize_agent(db, agent)

        logger.info("Agent 5178 created and initialized")
        return agent

    except Exception as e:
        logger.error(f"Failed to create Agent 5178: {e}")
        return None
    finally:
        db.close()