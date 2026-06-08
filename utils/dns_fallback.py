"""
WSL2 DNS 抢占解析：提前缓存域名 IP，DNS 挂掉时自动 fallback。

用法：
    with wsl_dns_fallback("api.deepseek.com"):
        # 此 scope 内 DNS 解析失败会自动走缓存
        ...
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
            logger.info(f"[DNS] Pre-resolved {hostname} -> {len(addrs)} IPs")
        except Exception as e:
            logger.warning(f"[DNS] Pre-resolve {hostname} failed: {e}")


def get_cached(hostname: str) -> Optional[List[Tuple]]:
    with _lock:
        return _dns_cache.get(hostname)


class wsl_dns_fallback:
    """WSL 下临时劫持 socket.getaddrinfo，DNS 挂掉时走缓存 IP。

    保持 URL 域名不变（SSL 证书匹配），只在建立 TCP 连接时劫持 DNS。
    """

    def __init__(self, *hostnames: str):
        self.hostnames = set(hostnames)

    def __enter__(self):
        if not _is_wsl:
            return self
        self._original = socket.getaddrinfo

        def _patched(host, port, family=0, type_=0, proto=0, flags=0):
            if host is not None:
                host_str = host.decode() if isinstance(host, bytes) else host
                if host_str in self.hostnames:
                    cached = get_cached(host_str)
                    if cached:
                        return cached
            return self._original(host, port, family, type_, proto, flags)

        socket.getaddrinfo = _patched
        return self

    def __exit__(self, *args):
        if not _is_wsl:
            return
        socket.getaddrinfo = self._original
