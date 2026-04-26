"""
静态网站托管服务 (Static Site Service)

提供用户二级域名静态网站空间的管理能力。
设计文档: docs/STATIC_SITE_DESIGN.md

Phase 1 实现：
- 站点创建/查询/删除（数据库管理）
- 文件管理（COS 对象存储）
"""

from dataclasses import dataclass
from typing import Optional, List
from datetime import datetime

from models.database import SessionLocal
from models.database import StaticSite as StaticSiteModel


@dataclass
class StaticSite:
    """静态站点数据模型"""
    id: int
    user_id: int
    subdomain: str          # 如 "lizidaren" → lizidaren.site.firstentrance.net
    root_path: str          # VFS 路径: /workspace/{user_id}/public_html/
    status: str             # active / suspended / deleted
    custom_cname: Optional[str] = None  # 用户自定义域名 CNAME
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


@dataclass
class SiteFile:
    """站点文件信息"""
    path: str        # 相对于 root_path 的路径，如 "css/style.css"
    size: int        # 文件大小（字节）
    is_dir: bool
    modified_at: Optional[datetime] = None


class StaticSiteService:
    """
    静态网站托管服务

    提供站点管理和文件管理功能。
    完整实现待 Phase 1-4 逐步完成。
    """

    # COS 存储路径前缀
    COS_STATIC_SITES_PREFIX = "firstentrance/static-sites/"

    def __init__(self, storage_service, vfs_service=None):
        """
        初始化静态站点服务

        Args:
            storage_service: StorageService 实例（COS 操作）
            vfs_service: VirtualFileSystem 服务（可选，用于 VFS 内文件操作）
        """
        self._storage = storage_service
        self._vfs = vfs_service

    # ==================== 站点管理 ====================

    def create_site(self, user_id: int, subdomain: str, custom_cname: str = None) -> StaticSite:
        """
        创建新站点

        Args:
            user_id: 用户 ID
            subdomain: 子域名前缀（如 "lizidaren"）
            custom_cname: 自定义域名（可选）

        Returns:
            StaticSite 实例

        Raises:
            ValueError: subdomain 格式无效或已被占用
        """
        # 验证 subdomain 格式（a-z, 0-9, -，最多63字符）
        if not self._validate_subdomain(subdomain):
            raise ValueError(f"Invalid subdomain: {subdomain}")

        root_path = f"/workspace/{user_id}/public_html/"

        db = SessionLocal()
        try:
            db_site = StaticSiteModel(
                user_id=str(user_id),
                subdomain=subdomain,
                root_path=root_path,
                status="active",
                custom_cname=custom_cname,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
            db.add(db_site)
            db.commit()
            db.refresh(db_site)
            return self._db_to_dataclass(db_site)
        finally:
            db.close()

    def get_site(self, site_id: int, user_id: int = None) -> Optional[StaticSite]:
        """
        获取站点详情

        Args:
            site_id: 站点 ID
            user_id: 用户 ID（可选，传入了则验证归属）

        Returns:
            StaticSite 或 None
        """
        db = SessionLocal()
        try:
            query = db.query(StaticSiteModel).filter(StaticSiteModel.id == site_id)
            if user_id is not None:
                query = query.filter(StaticSiteModel.user_id == str(user_id))
            row = query.first()
            if not row:
                return None
            return self._db_to_dataclass(row)
        finally:
            db.close()

    def list_user_sites(self, user_id: int) -> List[StaticSite]:
        """列出用户的所有站点"""
        db = SessionLocal()
        try:
            rows = db.query(StaticSiteModel).filter(
                StaticSiteModel.user_id == str(user_id),
                StaticSiteModel.status != "deleted"
            ).all()
            return [self._db_to_dataclass(r) for r in rows]
        finally:
            db.close()

    def update_site(self, site_id: int, user_id: int, **kwargs) -> Optional[StaticSite]:
        """
        更新站点配置

        Args:
            site_id: 站点 ID
            user_id: 用户 ID（用于权限验证）
            **kwargs: 可更新字段 (status, custom_cname)
        """
        allowed = {"status", "custom_cname"}
        update = {k: v for k, v in kwargs.items() if k in allowed}
        if not update:
            return self.get_site(site_id, user_id)

        update["updated_at"] = datetime.utcnow()
        db = SessionLocal()
        try:
            row = db.query(StaticSiteModel).filter(
                StaticSiteModel.id == site_id,
                StaticSiteModel.user_id == str(user_id)
            ).first()
            if not row:
                return None
            for k, v in update.items():
                setattr(row, k, v)
            db.commit()
            db.refresh(row)
            return self._db_to_dataclass(row)
        finally:
            db.close()

    def delete_site(self, site_id: int, user_id: int) -> bool:
        """删除站点（软删除，设置 status='deleted'）"""
        db = SessionLocal()
        try:
            row = db.query(StaticSiteModel).filter(
                StaticSiteModel.id == site_id,
                StaticSiteModel.user_id == str(user_id)
            ).first()
            if not row:
                return False
            row.status = "deleted"
            row.updated_at = datetime.utcnow()
            db.commit()
            return True
        finally:
            db.close()

    # ==================== 文件管理 ====================

    def list_files(self, site_id: int, user_id: int, path: str = "/") -> List[SiteFile]:
        """
        列出站点目录下的文件（COS 对象存储）

        Args:
            site_id: 站点 ID
            user_id: 用户 ID（权限验证）
            path: 相对于 root_path 的路径，默认 "/"

        Returns:
            SiteFile 列表

        Raises:
            PermissionError: 用户无权访问此站点
            ValueError: 站点不存在
        """
        # 获取站点信息
        site = self.get_site(site_id, user_id)
        if not site:
            raise ValueError(f"Site {site_id} not found or access denied")

        # 构建 COS 前缀
        cos_prefix = self.get_cos_key(site, path.lstrip("/"))
        if not cos_prefix.endswith("/"):
            cos_prefix += "/"

        # 从 COS 列出对象
        try:
            objects = self._storage.list_objects(cos_prefix)
            if not objects:
                return []

            files: List[SiteFile] = []
            prefix_len = len(cos_prefix)

            for obj in objects:
                key = obj["Key"]
                rel_path = key[prefix_len:].lstrip("/")

                if not rel_path:
                    continue

                # 提取一级目录/文件
                if "/" in rel_path:
                    # 子目录（取第一级）
                    dir_name = rel_path.split("/")[0]
                    if not any(f.path == dir_name for f in files):
                        files.append(SiteFile(
                            path=dir_name,
                            size=4096,
                            is_dir=True,
                            modified_at=None
                        ))
                else:
                    # 文件
                    files.append(SiteFile(
                        path=rel_path,
                        size=int(obj.get("Size", 0) or 0),
                        is_dir=False,
                        modified_at=self._parse_cos_date(obj.get("LastModified", ""))
                    ))

            return files
        except Exception as e:
            raise RuntimeError(f"Failed to list files: {e}")

    def upload_file(self, site_id: int, user_id: int, remote_path: str, content: bytes) -> bool:
        """
        上传文件到站点（COS 对象存储）

        Args:
            site_id: 站点 ID
            user_id: 用户 ID
            remote_path: 目标路径（如 "css/style.css"）
            content: 文件内容（字节）

        Returns:
            是否成功

        Raises:
            PermissionError: 用户无权访问此站点
            ValueError: 站点不存在或路径无效
        """
        # 获取站点信息
        site = self.get_site(site_id, user_id)
        if not site:
            raise ValueError(f"Site {site_id} not found or access denied")

        # 禁止上传到敏感路径
        if remote_path.startswith("/") or ".." in remote_path:
            raise ValueError(f"Invalid remote_path: {remote_path}")

        # 构建 COS key
        cos_key = self.get_cos_key(site, remote_path.lstrip("/"))

        # 上传到 COS
        try:
            self._storage.put_object(cos_key, content)
            return True
        except Exception as e:
            raise RuntimeError(f"Failed to upload file: {e}")

    def delete_file(self, site_id: int, user_id: int, remote_path: str) -> bool:
        """
        删除站点文件（COS 对象存储）

        Args:
            site_id: 站点 ID
            user_id: 用户 ID
            remote_path: 文件路径（如 "css/style.css"）

        Returns:
            是否成功

        Raises:
            PermissionError: 用户无权访问此站点
            ValueError: 站点不存在或路径无效
        """
        # 获取站点信息
        site = self.get_site(site_id, user_id)
        if not site:
            raise ValueError(f"Site {site_id} not found or access denied")

        # 禁止删除敏感路径
        if remote_path.startswith("/") or ".." in remote_path:
            raise ValueError(f"Invalid remote_path: {remote_path}")

        # 构建 COS key
        cos_key = self.get_cos_key(site, remote_path.lstrip("/"))

        # 从 COS 删除
        try:
            # 构建完整 URL 用于删除
            from config import settings
            url = f"https://{settings.TENCENT_COS_BUCKET}.cos.{settings.TENCENT_COS_REGION}.myqcloud.com/{cos_key}"
            return self._storage.delete_file(url)
        except Exception as e:
            raise RuntimeError(f"Failed to delete file: {e}")

    def get_file_content(self, site_id: int, user_id: int, remote_path: str) -> Optional[bytes]:
        """
        获取文件内容（COS 对象存储）

        Args:
            site_id: 站点 ID
            user_id: 用户 ID
            remote_path: 文件路径（如 "css/style.css"）

        Returns:
            文件内容（字节），不存在返回 None

        Raises:
            PermissionError: 用户无权访问此站点
            ValueError: 站点不存在或路径无效
        """
        # 获取站点信息
        site = self.get_site(site_id, user_id)
        if not site:
            raise ValueError(f"Site {site_id} not found or access denied")

        # 禁止访问敏感路径
        if remote_path.startswith("/") or ".." in remote_path:
            raise ValueError(f"Invalid remote_path: {remote_path}")

        # 构建 COS key
        cos_key = self.get_cos_key(site, remote_path.lstrip("/"))

        # 从 COS 下载
        try:
            return self._storage.get_file_content(cos_key)
        except Exception as e:
            raise RuntimeError(f"Failed to get file content: {e}")

    # ==================== 公开访问 ====================

    def get_public_url(self, site: StaticSite, file_path: str = "") -> str:
        """
        获取文件的公开访问 URL

        Args:
            site: StaticSite 实例
            file_path: 文件路径（相对于 root_path）

        Returns:
            公开访问 URL（通过 *.site.firstentrance.net 域名）
        """
        if file_path:
            return f"https://{site.subdomain}.site.firstentrance.net/{file_path}"
        return f"https://{site.subdomain}.site.firstentrance.net/"

    def get_cos_key(self, site: StaticSite, file_path: str = "") -> str:
        """
        获取 COS 对象 key

        Args:
            site: StaticSite 实例
            file_path: 文件路径（相对于 root_path）

        Returns:
            COS key，如 "firstentrance/static-sites/123/index.html"
        """
        user_id = str(site.user_id)
        prefix = self.COS_STATIC_SITES_PREFIX
        if file_path:
            return f"{prefix}{user_id}/{file_path}"
        return f"{prefix}{user_id}/"

    # ==================== 工具方法 ====================

    def _validate_subdomain(self, subdomain: str) -> bool:
        """
        验证子域名格式

        规则:
        - 长度 1-63
        - 字符: a-z, 0-9, -
        - 不能以 - 开头或结尾

        Returns:
            是否有效
        """
        if not subdomain or len(subdomain) > 63:
            return False
        import re
        if not re.match(r'^[a-z0-9]([a-z0-9-]*[a-z0-9])?$', subdomain):
            return False
        return True

    def check_subdomain_available(self, subdomain: str) -> bool:
        """检查 subdomain 是否可用"""
        db = SessionLocal()
        try:
            exists = db.query(StaticSiteModel).filter(
                StaticSiteModel.subdomain == subdomain,
                StaticSiteModel.status != "deleted"
            ).first()
            return exists is None
        finally:
            db.close()

    @staticmethod
    def _parse_cos_date(date_str: str) -> Optional[datetime]:
        """解析 COS LastModified 时间字符串"""
        if not date_str:
            return None
        try:
            return datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            try:
                return datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                return None

    def _db_to_dataclass(self, row: "StaticSiteModel") -> "StaticSite":
        """将数据库行转换为 dataclass 静态站点"""
        return StaticSite(
            id=row.id,
            user_id=int(row.user_id),
            subdomain=row.subdomain,
            root_path=row.root_path,
            status=row.status,
            custom_cname=row.custom_cname,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )