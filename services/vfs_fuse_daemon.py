"""
VFS FUSE 守护进程 - 将 VirtualFileSystem 挂载为本地目录

通过 pyfuse3 将基于腾讯云 COS 的虚拟文件系统暴露为本地 FUSE 挂载点，
使所有程序（cat、ls、vim、python、node 等）都能透明访问。

所有 FUSE 回调均为 async def（pyfuse3 要求）。
"""

import os
import stat
import errno
import logging
from typing import Dict, Optional, Tuple

import pyfuse3

logger = logging.getLogger(__name__)

# 根目录 inode
ROOT_INODE = 1
# 文件句柄起始值
FH_START = 2


def _make_attr(inode: int, entry_type: str, size: int, mtime: float,
               nlink: int, uid: int, gid: int, cache_ttl: float) -> pyfuse3.EntryAttributes:
    """创建 pyfuse3 EntryAttributes"""
    attr = pyfuse3.EntryAttributes()
    attr.st_ino = inode
    attr.generation = 0
    attr.attr_timeout = cache_ttl
    attr.entry_timeout = cache_ttl
    if entry_type == "directory":
        attr.st_mode = stat.S_IFDIR | 0o755
        attr.st_nlink = max(nlink, 2)
    else:
        attr.st_mode = stat.S_IFREG | 0o644
        attr.st_nlink = nlink
    attr.st_uid = uid
    attr.st_gid = gid
    attr.st_size = size
    attr.st_atime = mtime
    attr.st_mtime = mtime
    attr.st_ctime = mtime
    attr.st_blksize = 512
    attr.st_blocks = max((size + 511) // 512, 1)
    return attr


class VFSFuseDaemon(pyfuse3.Operations):
    """
    pyfuse3 Operations 实现，将 VFS 操作代理到 VirtualFileSystem。

    所有回调方法均为 async def，路径参数为 bytes 类型。
    """

    def __init__(self, vfs, mount_dir: str, cache_ttl: int = 60):
        super().__init__()
        self.vfs = vfs
        self.mount_dir = mount_dir
        self.cache_ttl = cache_ttl
        self.uid = os.getuid()
        self.gid = os.getgid()

        # inode ↔ vpath 双向映射
        self._inode_to_path: Dict[int, str] = {ROOT_INODE: "/"}
        self._path_to_inode: Dict[str, int] = {"/": ROOT_INODE}
        self._next_inode = ROOT_INODE + 1

        # 文件句柄管理: fh -> {inode, path, content}
        self._open_files: Dict[int, dict] = {}
        self._next_fh = FH_START

    # ── 内部辅助方法 ──────────────────────────────────────────────

    def _resolve_path(self, inode: int) -> str:
        """通过 inode 反查虚拟路径"""
        path = self._inode_to_path.get(inode)
        if path is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        return path

    def _get_inode(self, vpath: str) -> int:
        """获取虚拟路径的 inode，不存在则分配新 inode"""
        vpath = vpath.rstrip("/") or "/"
        if vpath in self._path_to_inode:
            return self._path_to_inode[vpath]
        inode = self._next_inode
        self._next_inode += 1
        self._path_to_inode[vpath] = inode
        self._inode_to_path[inode] = vpath
        return inode

    def _ensure_inode(self, vpath: str) -> int:
        """确保路径有 inode（仅注册已存在的）"""
        vpath = vpath.rstrip("/") or "/"
        if vpath in self._path_to_inode:
            return self._path_to_inode[vpath]
        # 使用 VFS 的 inode 生成
        cos_key, _ = self.vfs._resolve_path(vpath)
        inode = self.vfs._gen_inode(cos_key)
        # 确保 inode 不冲突且 > 0
        while inode in self._inode_to_path or inode == 0:
            inode = (inode + 1) % (10 ** 8)
            if inode == 0:
                inode = 1
        self._path_to_inode[vpath] = inode
        self._inode_to_path[inode] = vpath
        return inode

    def _vpath_from_parent(self, parent_inode: int, name: str) -> str:
        """从父 inode 和子名拼接虚拟路径"""
        parent_path = self._resolve_path(parent_inode)
        if parent_path == "/":
            return f"/{name}"
        return f"{parent_path}/{name}"

    def _get_entry_attr(self, vpath: str, entry: "VirtualDirEntry") -> pyfuse3.EntryAttributes:
        """从 VirtualDirEntry 构造 EntryAttributes"""
        inode = self._ensure_inode(vpath)
        return _make_attr(
            inode=inode,
            entry_type=entry.type,
            size=entry.size,
            mtime=entry.mtime,
            nlink=entry.nlink,
            uid=self.uid,
            gid=self.gid,
            cache_ttl=self.cache_ttl,
        )

    def _find_entry(self, parent_inode: int, name: str) -> Optional[Tuple[str, "VirtualDirEntry"]]:
        """在父目录中查找名为 name 的子条目，返回 (vpath, entry) 或 None"""
        parent_path = self._resolve_path(parent_inode)
        child_path = self._vpath_from_parent(parent_inode, name)

        # 获取父目录的 COS 前缀
        cos_prefix, err = self.vfs._resolve_to_dir_prefix(parent_path)
        if err:
            return None

        try:
            entries = self.vfs._parse_dir_contents(cos_prefix)
        except Exception as e:
            logger.warning(f"FUSE _find_entry error: {e}")
            return None

        for entry in entries:
            if entry.name == name:
                return (child_path, entry)
        return None

    def _get_dir_entries(self, parent_inode: int):
        """获取目录内容列表（包含 . 和 ..）"""
        from services.virtual_filesystem import VirtualDirEntry

        parent_path = self._resolve_path(parent_inode)
        cos_prefix, err = self.vfs._resolve_to_dir_prefix(parent_path)
        if err:
            logger.warning(f"FUSE _get_dir_entries: cannot resolve {parent_path}")
            return []

        try:
            entries = list(self.vfs._parse_dir_contents(cos_prefix))
        except Exception as e:
            logger.warning(f"FUSE _get_dir_entries error: {e}")
            entries = []

        # 添加 . 和 ..
        dot = VirtualDirEntry(
            name=".", path="", type="directory", size=4096,
            mtime=0, mode="drwxr-xr-x", inode=parent_inode, is_hidden=False, nlink=2
        )
        if parent_path == "/":
            parent_of_parent = "/"
        else:
            parent_of_parent = "/" + "/".join(parent_path.split("/")[:-1]) if "/" in parent_path[1:] else "/"
        parent_inode_id = self._get_inode(parent_of_parent)
        dotdot = VirtualDirEntry(
            name="..", path="", type="directory", size=4096,
            mtime=0, mode="drwxr-xr-x", inode=parent_inode_id, is_hidden=False, nlink=2
        )

        return [dot, dotdot] + entries

    # ── FUSE 回调方法 ─────────────────────────────────────────────

    async def lookup(self, parent_inode: int, name: bytes,
                     ctx: pyfuse3.RequestContext) -> pyfuse3.EntryAttributes:
        """在父目录中查找子条目"""
        name_str = name.decode("utf-8", errors="replace")
        result = self._find_entry(parent_inode, name_str)
        if result is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        vpath, entry = result
        return self._get_entry_attr(vpath, entry)

    async def getattr(self, inode: int,
                      ctx: pyfuse3.RequestContext) -> pyfuse3.EntryAttributes:
        """获取 inode 的属性"""
        vpath = self._resolve_path(inode)

        # 根目录特殊处理
        if vpath == "/":
            return _make_attr(
                inode=ROOT_INODE, entry_type="directory", size=4096,
                mtime=0, nlink=2, uid=self.uid, gid=self.gid,
                cache_ttl=self.cache_ttl,
            )

        # 通过父目录查找
        parent_path = "/" + "/".join(vpath.strip("/").split("/")[:-1])
        if not parent_path or parent_path == "":
            parent_path = "/"
        name = vpath.rstrip("/").split("/")[-1]

        parent_inode_num = self._get_inode(parent_path)
        result = self._find_entry(parent_inode_num, name)
        if result is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        _, entry = result
        return self._get_entry_attr(vpath, entry)

    async def getdirentries(self, inode: int, offset: int) -> list:
        """读取目录内容"""
        entries = self._get_dir_entries(inode)
        direntries = []
        for i, entry in enumerate(entries):
            if i < offset:
                continue
            name_bytes = entry.name.encode("utf-8", errors="replace")

            if entry.name == ".":
                entry_inode = inode
            elif entry.name == "..":
                parent = "/" + "/".join(self._resolve_path(inode).split("/")[:-1]) if "/" in self._resolve_path(inode)[1:] else "/"
                entry_inode = self._get_inode(parent)
            else:
                child_path = self._vpath_from_parent(inode, entry.name)
                entry_inode = self._ensure_inode(child_path)

            attr = self._get_entry_attr(
                self._vpath_from_parent(inode, entry.name) if entry.name not in (".", "..") else "/",
                entry,
            )
            direntries.append((name_bytes, attr, i + 1))
        return direntries

    async def open(self, inode: int, flags: int,
                   ctx: pyfuse3.RequestContext) -> pyfuse3.FileInfo:
        """打开文件"""
        vpath = self._resolve_path(inode)
        if vpath == "/":
            raise pyfuse3.FUSEError(errno.EISDIR)

        # 验证文件存在
        parent_path = "/" + "/".join(vpath.strip("/").split("/")[:-1])
        if not parent_path or parent_path == "":
            parent_path = "/"
        name = vpath.rstrip("/").split("/")[-1]
        parent_inode = self._get_inode(parent_path)
        if self._find_entry(parent_inode, name) is None:
            raise pyfuse3.FUSEError(errno.ENOENT)

        fh = self._next_fh
        self._next_fh += 1
        self._open_files[fh] = {"inode": inode, "path": vpath}
        return pyfuse3.FileInfo(fh=fh)

    async def read(self, fh: int, offset: int, size: int) -> bytes:
        """读取文件内容"""
        file_info = self._open_files.get(fh)
        if file_info is None:
            raise pyfuse3.FUSEError(errno.EBADF)

        vpath = file_info["path"]
        content = self.vfs._read_file(vpath)
        if content.startswith("Error:"):
            raise pyfuse3.FUSEError(errno.EIO)

        data = content.encode("utf-8", errors="replace")
        if offset >= len(data):
            return b""
        return data[offset:offset + size]

    async def write(self, fh: int, offset: int, buf: bytes) -> int:
        """写入文件内容"""
        file_info = self._open_files.get(fh)
        if file_info is None:
            raise pyfuse3.FUSEError(errno.EBADF)

        vpath = file_info["path"]
        new_content = buf.decode("utf-8", errors="replace")

        # 非 offset=0 写入：需要先读后写
        if offset > 0:
            existing = self.vfs._read_file(vpath)
            if existing.startswith("Error:"):
                existing = ""
            # 填充到 offset
            if len(existing) < offset:
                existing = existing + "\0" * (offset - len(existing))
            new_content = existing[:offset] + new_content

        result = self.vfs.echo(new_content, vpath)
        if result.startswith("Error:") or not result.startswith("OK"):
            raise pyfuse3.FUSEError(errno.EIO)
        return len(buf)

    async def create(self, parent_inode: int, name: bytes, mode: int, flags: int,
                     ctx: pyfuse3.RequestContext) -> Tuple[pyfuse3.FileInfo, pyfuse3.EntryAttributes]:
        """创建新文件"""
        name_str = name.decode("utf-8", errors="replace")
        vpath = self._vpath_from_parent(parent_inode, name_str)

        result = self.vfs.touch(vpath)
        if not result.startswith("OK"):
            raise pyfuse3.FUSEError(errno.EIO)

        inode = self._ensure_inode(vpath)
        fh = self._next_fh
        self._next_fh += 1
        self._open_files[fh] = {"inode": inode, "path": vpath}

        attr = _make_attr(
            inode=inode, entry_type="file", size=0, mtime=0,
            nlink=1, uid=self.uid, gid=self.gid, cache_ttl=self.cache_ttl,
        )
        return (pyfuse3.FileInfo(fh=fh), attr)

    async def mkdir(self, parent_inode: int, name: bytes, mode: int,
                    ctx: pyfuse3.RequestContext) -> pyfuse3.EntryAttributes:
        """创建目录"""
        name_str = name.decode("utf-8", errors="replace")
        vpath = self._vpath_from_parent(parent_inode, name_str)

        result = self.vfs.mkdir(vpath)
        if not result.startswith("OK"):
            raise pyfuse3.FUSEError(errno.EIO)

        inode = self._ensure_inode(vpath)
        return _make_attr(
            inode=inode, entry_type="directory", size=4096, mtime=0,
            nlink=2, uid=self.uid, gid=self.gid, cache_ttl=self.cache_ttl,
        )

    async def unlink(self, parent_inode: int, name: bytes,
                     ctx: pyfuse3.RequestContext) -> None:
        """删除文件"""
        name_str = name.decode("utf-8", errors="replace")
        vpath = self._vpath_from_parent(parent_inode, name_str)

        # 检查存在
        result = self._find_entry(parent_inode, name_str)
        if result is None:
            raise pyfuse3.FUSEError(errno.ENOENT)
        child_path, entry = result
        if entry.type == "directory":
            raise pyfuse3.FUSEError(errno.EISDIR)

        rm_result = self.vfs.rm(vpath, recursive=False, force=True)
        if not rm_result.startswith("OK"):
            raise pyfuse3.FUSEError(errno.EIO)

    async def rmdir(self, parent_inode: int, name: bytes,
                    ctx: pyfuse3.RequestContext) -> None:
        """删除目录"""
        name_str = name.decode("utf-8", errors="replace")
        vpath = self._vpath_from_parent(parent_inode, name_str)

        rm_result = self.vfs.rmdir(vpath)
        if not rm_result.startswith("OK"):
            # rmdir 可能因为非空失败
            raise pyfuse3.FUSEError(errno.ENOTEMPTY)

    async def rename(self, old_parent_inode: int, old_name: bytes,
                     new_parent_inode: int, new_name: bytes, flags: int,
                     ctx: pyfuse3.RequestContext) -> None:
        """重命名/移动文件或目录"""
        old_name_str = old_name.decode("utf-8", errors="replace")
        new_name_str = new_name.decode("utf-8", errors="replace")
        src = self._vpath_from_parent(old_parent_inode, old_name_str)
        dst = self._vpath_from_parent(new_parent_inode, new_name_str)

        result = self.vfs.mv(src, dst)
        if not result.startswith("OK"):
            raise pyfuse3.FUSEError(errno.EIO)

        # 更新 inode 映射
        if src in self._path_to_inode:
            inode = self._path_to_inode.pop(src)
            self._path_to_inode[dst] = inode
            self._inode_to_path[inode] = dst

    async def flush(self, fh: int) -> None:
        """刷新文件缓冲区"""
        # 无操作，VFS 即时写入
        pass

    async def release(self, fh: int) -> None:
        """释放文件句柄"""
        self._open_files.pop(fh, None)

    async def statfs(self, inode: int,
                     ctx: pyfuse3.RequestContext) -> pyfuse3.StatvfsData:
        """文件系统统计信息"""
        stats = pyfuse3.StatvfsData()
        stats.f_bsize = 512
        stats.f_frsize = 512
        stats.f_blocks = 100 * 1024 * 1024 // 512  # 100 GB (估算)
        stats.f_bfree = 50 * 1024 * 1024 // 512
        stats.f_bavail = 50 * 1024 * 1024 // 512
        stats.f_files = 1000000
        stats.f_ffree = 500000
        stats.f_favail = 500000
        stats.f_flag = 0
        stats.f_namemax = 255
        return stats


# ── 后台启动 / 卸载 ──────────────────────────────────────────────

import asyncio


def start_fuse_background(vfs, mount_dir, cache_ttl=60):
    """在后台线程启动 FUSE 守护进程"""
    import threading
    import subprocess

    def _run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            # 清理旧的挂载
            subprocess.run(["fusermount3", "-u", mount_dir], capture_output=True)
            os.makedirs(mount_dir, exist_ok=True)

            ops = VFSFuseDaemon(vfs, mount_dir, cache_ttl)
            loop.run_until_complete(pyfuse3.init(ops, mount_dir, set()))
            logger.info(f"FUSE daemon mounted at {mount_dir}")
            loop.run_until_complete(pyfuse3.main())
        except Exception as e:
            logger.error(f"FUSE daemon error: {e}")
        finally:
            loop.close()

    os.makedirs(mount_dir, exist_ok=True)
    thread = threading.Thread(target=_run, daemon=True, name="fuse-daemon")
    thread.start()
    return thread


def unmount_fuse(mount_dir):
    """卸载 FUSE 挂载点"""
    import subprocess
    try:
        subprocess.run(["fusermount3", "-u", mount_dir], capture_output=True, timeout=10)
        logger.info(f"FUSE unmounted: {mount_dir}")
    except Exception as e:
        logger.warning(f"FUSE unmount warning: {e}")
