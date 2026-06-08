"""
WSL2 DNS 抢占解析：启动时缓存域名 IP，运行时 DNS 失败自动 fallback。

用法：
    # 启动时预热
    pre_resolve("api.deepseek.com", "open.bigmodel.cn")

    # 安装全局 fallback（WSL 下永久生效）
    install_global_fallback()
"""

import logging
import socket
import threading
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# 全局 DNS 缓存
_dns_cache: Dict[str, List[Tuple]] = {}
_lock = threading.Lock()

# 原始 getaddrinfo
_original_getaddrinfo = socket.getaddrinfo

# WSL 检测
_is_wsl = "microsoft" in __import__("platform").uname().release.lower()


def pre_resolve(*hostnames: str) -> None:
    """在启动时预热解析域名并缓存"""
    for hostname in hostnames:
        try:
            addrs = _original_getaddrinfo(hostname, 443)
            with _lock:
                _dns_cache[hostname] = addrs
            logger.info(f"✅ [DNS] Pre-resolved {hostname} -> {len(addrs)} IPs")
        except Exception as e:
            logger.warning(f"⚠️ [DNS] Pre-resolve {hostname} failed: {e}")


def get_cached(hostname: str) -> Optional[List[Tuple]]:
    with _lock:
        return _dns_cache.get(hostname)


def install_global_fallback() -> None:
    """安装全局 socket.getaddrinfo 补丁（仅 WSL）。

    DNS 解析失败时自动走缓存 IP，保持 URL 域名不变（SSL 证书匹配）。
    只在 TCP 连接层替换 IP，不修改业务代码。
    """
    if not _is_wsl:
        logger.debug("[DNS] Not WSL, skipping global fallback")
        return

    def _patched(host, port, family=0, type_=0, proto=0, flags=0):
        if host is not None:
            host_str = host.decode() if isinstance(host, bytes) else host
            try:
                return _original_getaddrinfo(host, port, family, type_, proto, flags)
            except Exception:
                cached = get_cached(host_str)
                if cached:
                    return cached
                raise

    socket.getaddrinfo = _patched
    logger.info("✅ [DNS] Installed global fallback (WSL)")
