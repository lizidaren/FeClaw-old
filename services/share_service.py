"""
分享链接服务 - 创建安全的文件分享链接
"""
import hashlib
import hmac
import json
import time
import base64
import logging
from typing import Optional
from config import settings

logger = logging.getLogger(__name__)

# HMAC 签名密钥（派生自 JWT_SECRET）
_SHARE_SECRET = hashlib.sha256(f"share:{settings.JWT_SECRET}".encode()).digest()


def _encode_share_token(vfs_path: str, expires_at: int) -> str:
    """编码分享 token：base64(expires_at|path|signature)"""
    payload = f"{expires_at}|{vfs_path}"
    sig = hmac.new(_SHARE_SECRET, payload.encode(), hashlib.sha256).hexdigest()[:16]
    token = f"{expires_at}|{vfs_path}|{sig}"
    return base64.urlsafe_b64encode(token.encode()).decode().rstrip("=")


def decode_share_token(token: str) -> Optional[str]:
    """解码分享 token，验证签名和过期时间，返回 vfs_path 或 None"""
    try:
        # 补齐 base64 padding
        padding = 4 - len(token) % 4
        if padding != 4:
            token += "=" * padding
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        parts = raw.rsplit("|", 2)
        if len(parts) != 3:
            return None
        expires_at_str, vfs_path, sig = parts
        expires_at = int(expires_at_str)

        # 校验过期
        if time.time() > expires_at:
            return None

        # 校验签名
        payload = f"{expires_at}|{vfs_path}"
        expected_sig = hmac.new(_SHARE_SECRET, payload.encode(), hashlib.sha256).hexdigest()[:16]
        if not hmac.compare_digest(sig, expected_sig):
            return None

        return vfs_path
    except Exception:
        return None


def create_share_link(
    vfs_path: str = "",
    mode: str = "share",
    password: Optional[str] = None,
    user_id: Optional[str] = None,
    expires_hours: int = 168,
) -> Optional[dict]:
    """
    创建文件分享链接

    Args:
        vfs_path: VFS 文件路径
        mode: "share" 生成 token 链接, "path" 直接路径映射
        password: 可选密码保护（预留）
        user_id: 用户 ID（预留）
        expires_hours: 过期时间（小时）

    Returns:
        {"url": "..."} 或 None
    """
    try:
        if mode == "path":
            url = f"https://{settings.FECLAW_STATIC_DOMAIN}/share/{vfs_path.lstrip('/')}"
            return {"url": url}

        # share 模式：签名 token 链接
        expires_at = int(time.time()) + expires_hours * 3600
        token = _encode_share_token(vfs_path, expires_at)
        url = f"https://{settings.FECLAW_DOMAIN}/share/{token}"

        if password:
            logger.info(f"Share link with password created for {vfs_path} by {user_id}")
        else:
            logger.info(f"Share link created for {vfs_path} by {user_id}")

        return {"url": url, "token": token, "expires_at": expires_at}
    except Exception as e:
        logger.error(f"Failed to create share link: {e}")
        return None
