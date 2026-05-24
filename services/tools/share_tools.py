"""
Agent 工具服务 - 分享/登录工具
包含 create_share_link, generate_totp
"""

import logging
from typing import Optional

from services.tool_registry import tool
from services.tools.base import AgentToolsServiceBase

logger = logging.getLogger(__name__)


class ShareToolsMixin(AgentToolsServiceBase):
    """分享/登录工具 Mixin"""

    @tool(description="创建文件分享链接", category="file")
    def create_share_link(
        self,
        path: str,
        mode: str = "share",
        password: Optional[str] = None
    ) -> str:
        """
        创建分享链接

        Args:
            path: VFS文件路径，如 "workspace/output/test.2dggb"
            mode: "share" 生成 hash 链接 或 "path" 路径映射
            password: 可选密码保护

        Returns:
            分享链接 URL
        """
        from services.share_service import create_share_link as _create_share_link

        vfs_path = path
        if not vfs_path.startswith("/"):
            vfs_path = f"/{vfs_path}"

        result = _create_share_link(
            vfs_path=vfs_path,
            mode=mode,
            password=password,
            user_id=self.user_id,
            expires_hours=24 * 7,  # 默认7天过期
            agent_hash=self.agent_hash,
        )

        if result is None:
            return "Error: 创建分享链接失败（可能是敏感文件或无效路径）"

        return result["url"]

    @tool(description="生成一次性登录码（用于登录静态网站文件管理器）。当用户想要访问工作区文件管理界面时调用此工具。", category="agent")
    def generate_totp(self, description: str = "登录文件管理器") -> str:
        """
        生成一次性登录码（用于登录静态网站文件管理器）

        当用户想要访问工作区文件管理界面时，生成一个 6 位登录码。
        用户在 https://{hash}.feclaw.chat/files/?totp=123456 访问即可登录。

        Args:
            description: 登录用途描述，默认为"登录文件管理器"

        Returns:
            包含登录码和完整链接的提示信息
        """
        from services.totp_service import totp_service
        from models.database import SessionLocal
        from models.agent_profile import AgentProfile
        from config import settings

        db = SessionLocal()
        try:
            agent = db.query(AgentProfile).filter(
                AgentProfile.user_id == int(self.user_id)
            ).first()

            if not agent:
                agent = totp_service.create_agent(int(self.user_id))

            code = totp_service.generate_code(agent.totp_secret)

            from datetime import datetime, timedelta
            expire = datetime.now() + timedelta(minutes=5)

            return f"""Code: {code}
过期时间: {expire.strftime("%Y-%m-%d %H:%M:%S")}
面板链接: https://{agent.hash}.{settings.FECLAW_CDN_DOMAIN}/login?totp={code}

以上输出具有强时效性，务必在下次重新调用此工具，以获得最新结果"""
        finally:
            db.close()
