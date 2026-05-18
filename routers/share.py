"""
分享链接路由 - 解析分享 token 并重定向/提供文件
"""
from fastapi import APIRouter, HTTPException, Depends
from fastapi.responses import RedirectResponse, FileResponse
from sqlalchemy.orm import Session
from services.share_service import decode_share_token
from models.database import get_db
from config import settings
import os

router = APIRouter(tags=["share"])


@router.get("/share/{token}")
async def resolve_share(token: str, db: Session = Depends(get_db)):
    """
    解析分享链接 token，返回文件或重定向
    """
    vfs_path = decode_share_token(token, db=db)
    if not vfs_path:
        raise HTTPException(status_code=404, detail="分享链接无效或已过期")

    # 尝试找到实际文件
    # VFS 路径映射到实际文件系统
    base_dirs = [
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "vfs"),
        "/tmp/feclaw-fuse",
    ]

    for base in base_dirs:
        full_path = os.path.join(base, vfs_path.lstrip("/"))
        if os.path.isfile(full_path):
            return FileResponse(full_path, filename=os.path.basename(vfs_path))

    # 如果找不到本地文件，尝试通过 static domain 重定向
    static_url = f"https://{settings.FECLAW_STATIC_DOMAIN}/share/{vfs_path.lstrip('/')}"
    return RedirectResponse(url=static_url)
