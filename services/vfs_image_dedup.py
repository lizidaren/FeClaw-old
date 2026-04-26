"""
VFS Image Deduplication Service - 按 hash+大小避免重复存储图片

功能：
- 检测重复图片（基于 SHA256 hash + 文件大小）
- 复用已存在的图片，不重复上传
- 维护图片 hash 清单（存储在 COS）

原理：
- 用户上传图片时，先计算 hash+size
- 查询 manifest 中是否存在相同 hash+size 的记录
- 如果存在，返回已存储的 VFS 路径；如果不存在，上传并记录

用途：
- VFS cp/mv/echo 操作时检查是否重复
- workspace_service 上传图片时去重
"""

import json
import hashlib
from dataclasses import dataclass
from typing import Optional, Tuple, Dict
from datetime import datetime, timezone

from services.storage_service import get_storage_service


@dataclass
class ImageRecord:
    """图片记录"""
    vfs_path: str         # VFS 路径（如 /workspace/images/xxx.png）
    cos_key: str          # COS 存储 key
    size: int             # 文件大小（字节）
    sha256_hash: str      # SHA256 内容哈希
    uploaded_at: str      # 上传时间（ISO 格式）
    original_filename: str  # 原始文件名（如果有）


class VFSImageDeduplicationService:
    """
    VFS 图片去重服务
    
    用法：
    
    ```python
    from services.vfs_image_dedup import VFSImageDeduplicationService
    
    dedup = VFSImageDeduplicationService(user_id="123")
    
    # 检查图片是否重复（返回已存在的 VFS 路径或 None）
    existing_path = dedup.find_duplicate(image_bytes)  # 注意：参数为 bytes，不是 BytesIO
    
    # 注册新图片到去重清单
    dedup.register_image("/workspace/images/photo.png", image_bytes, original_filename="photo.jpg")
    
    # 批量检查（cp/mv 时用）
    is_dup, existing = dedup.check_duplicate_for_path("/workspace/images/photo.png", image_bytes)
    ```
    """

    # Manifest 存储路径前缀
    MANIFEST_PREFIX = ".vfs_images_dedup"
    MANIFEST_NAME = "_manifest.json"

    def __init__(self, user_id: str, storage_service=None):
        self.user_id = str(user_id)
        self._storage = storage_service
        self._manifest_cache: Optional[Dict] = None

    @property
    def storage(self):
        if self._storage is None:
            self._storage = get_storage_service()
        return self._storage

    def _manifest_key(self) -> str:
        """获取 manifest 文件的 COS key"""
        return f"{self.MANIFEST_PREFIX}/{self.user_id}/{self.MANIFEST_NAME}"

    def _get_manifest(self) -> Dict:
        """
        获取图片去重清单（从 COS 加载或创建空清单）
        
        Manifest 结构：
        {
            "images": {
                "{sha256_hash}_{size}": {
                    "vfs_path": "/workspace/images/xxx.png",
                    "cos_key": "firstentrance/mistakes/user_123/workspace/images/xxx.png",
                    "size": 12345,
                    "sha256_hash": "abc123...",
                    "uploaded_at": "2026-04-20T03:30:00",
                    "original_filename": "photo.jpg"
                }
            }
        }
        """
        if self._manifest_cache is not None:
            return self._manifest_cache

        manifest_key = self._manifest_key()
        content = self.storage.get_file_content(manifest_key)

        if content:
            try:
                self._manifest_cache = json.loads(content.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._manifest_cache = {"images": {}}
        else:
            self._manifest_cache = {"images": {}}

        return self._manifest_cache

    def _save_manifest(self, manifest: Dict) -> bool:
        """保存 manifest 到 COS"""
        try:
            manifest_key = self._manifest_key()
            content = json.dumps(manifest, ensure_ascii=False, indent=2)
            self.storage.put_object(manifest_key, content.encode("utf-8"))
            self._manifest_cache = manifest
            return True
        except Exception as e:
            print(f"[VFSImageDedup] 保存 manifest 失败: {e}")
            return False

    def _compute_hash_and_size(self, data: bytes) -> Tuple[str, int]:
        """计算图片的 SHA256 hash 和大小"""
        hash_sha256 = hashlib.sha256(data).hexdigest()
        return hash_sha256, len(data)

    def _make_key(self, sha256_hash: str, size: int) -> str:
        """生成去重查找的 key"""
        return f"{sha256_hash}_{size}"

    def find_duplicate(self, image_data: bytes) -> Optional[str]:
        """
        检查图片数据是否已存在

        Args:
            image_data: 图片字节数据

        Returns:
            已存在的 VFS 路径，如果不存在返回 None
        """
        sha256_hash, size = self._compute_hash_and_size(image_data)
        dedup_key = self._make_key(sha256_hash, size)

        manifest = self._get_manifest()
        image_info = manifest.get("images", {}).get(dedup_key)

        if image_info:
            print(f"[VFSImageDedup] 找到重复图片: {image_info['vfs_path']} (hash={sha256_hash[:16]}..., size={size})")
            return image_info["vfs_path"]

        return None

    def register_image(self, vfs_path: str, image_data: bytes, original_filename: str = "") -> bool:
        """
        将新图片注册到去重清单

        Args:
            vfs_path: VFS 路径（如 /workspace/images/photo.png）
            image_data: 图片字节数据
            original_filename: 原始文件名（可选）

        Returns:
            是否注册成功
        """
        # 如果图片已存在，不重复注册
        existing = self.find_duplicate(image_data)
        if existing and existing != vfs_path:
            print(f"[VFSImageDedup] 图片已存在，跳过注册: {existing}")
            return False

        sha256_hash, size = self._compute_hash_and_size(image_data)
        dedup_key = self._make_key(sha256_hash, size)

        manifest = self._get_manifest()
        from datetime import datetime
        manifest["images"][dedup_key] = {
            "vfs_path": vfs_path,
            "cos_key": "",  # COS key 由调用方设置
            "size": size,
            "sha256_hash": sha256_hash,
            "uploaded_at": datetime.now(timezone.utc).isoformat(),
            "original_filename": original_filename
        }

        return self._save_manifest(manifest)

    def check_duplicate_for_path(self, vfs_path: str, image_data: bytes) -> Tuple[bool, Optional[str]]:
        """
        检查并返回结果（用于 cp/mv 操作前的决策）

        Args:
            vfs_path: 目标 VFS 路径
            image_data: 图片字节数据

        Returns:
            (is_duplicate, existing_vfs_path)
        """
        existing_path = self.find_duplicate(image_data)
        if existing_path:
            return True, existing_path
        return False, None

    def get_image_info(self, sha256_hash: str, size: int) -> Optional[Dict]:
        """
        根据 hash+size 获取图片记录信息

        Args:
            sha256_hash: SHA256 哈希值
            size: 文件大小

        Returns:
            图片记录 dict，如果不存在返回 None
        """
        dedup_key = self._make_key(sha256_hash, size)
        manifest = self._get_manifest()
        return manifest.get("images", {}).get(dedup_key)

    def stats(self) -> Dict:
        """
        获取去重统计信息

        Returns:
            {"total_images": N, "total_size": bytes, "dedup_count": M}
        """
        manifest = self._get_manifest()
        images = manifest.get("images", {})

        total_size = sum(img.get("size", 0) for img in images.values())

        return {
            "total_images": len(images),
            "total_size": total_size,
            "manifest_key": self._manifest_key()
        }