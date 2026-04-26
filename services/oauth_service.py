"""
OAuth Client 服务
处理与 FirstEntrancePlatform 的 OAuth 认证流程
"""

import httpx
from typing import Optional, Dict, Any
from urllib.parse import urlencode, urljoin
from jose import JWTError, jwt
from datetime import datetime, timedelta
import logging

from config import settings

logger = logging.getLogger(__name__)


class OAuthService:
    """OAuth Client 服务类"""

    def __init__(self):
        self.provider_url = settings.OAUTH_PROVIDER_URL
        self.client_id = settings.OAUTH_CLIENT_ID
        self.client_secret = settings.OAUTH_CLIENT_SECRET
        self.redirect_uri = settings.OAUTH_REDIRECT_URI

        # OAuth 端点
        self.authorize_url = urljoin(self.provider_url, "/oauth/authorize")
        self.token_url = urljoin(self.provider_url, "/oauth/token")
        self.userinfo_url = urljoin(self.provider_url, "/oauth/userinfo")

    def get_authorize_url(self, state: str) -> str:
        """生成授权 URL，重定向到 Platform 登录"""
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "state": state,
            "scope": "openid profile"
        }
        return f"{self.authorize_url}?{urlencode(params)}"

    async def exchange_code_for_token(self, code: str) -> Optional[Dict[str, Any]]:
        """用授权码换取 token"""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    self.token_url,
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                        "redirect_uri": self.redirect_uri
                    },
                    headers={"Accept": "application/json"}
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to exchange code for token: {e}")
            return None

    async def refresh_token(self, refresh_token: str) -> Optional[Dict[str, Any]]:
        """刷新 token"""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    self.token_url,
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                        "client_id": self.client_id,
                        "client_secret": self.client_secret
                    },
                    headers={"Accept": "application/json"}
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to refresh token: {e}")
            return None

    async def get_userinfo(self, access_token: str) -> Optional[Dict[str, Any]]:
        """获取用户信息"""
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    self.userinfo_url,
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Accept": "application/json"
                    }
                )
                response.raise_for_status()
                return response.json()
        except httpx.HTTPError as e:
            logger.error(f"Failed to get userinfo: {e}")
            return None

    def verify_platform_jwt(self, token: str, platform_secret: str = None) -> Optional[Dict[str, Any]]:
        """
        验证 Platform 签发的 JWT
        注意：如果 Platform 使用自己的 JWT_SECRET，需要配置
        """
        # 如果没有提供 platform_secret，使用默认配置
        secret = platform_secret or "platform_secret_key"

        try:
            payload = jwt.decode(
                token,
                secret,
                algorithms=["HS256"],
                audience=self.client_id
            )
            return payload
        except JWTError as e:
            logger.error(f"Failed to verify platform JWT: {e}")
            return None

    def create_local_jwt(self, user_info: Dict[str, Any]) -> str:
        """
        根据 Platform 返回的用户信息创建本地 JWT
        用于后续 API 认证
        """
        payload = {
            "sub": user_info.get("sub") or user_info.get("user_id"),
            "username": user_info.get("username") or user_info.get("name"),
            "email": user_info.get("email"),
            "platform_user_id": user_info.get("sub"),
            "iat": datetime.utcnow(),
            "exp": datetime.utcnow() + timedelta(hours=settings.JWT_EXPIRE_HOURS)
        }
        return jwt.encode(payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)


# 全局服务实例
oauth_service = OAuthService()