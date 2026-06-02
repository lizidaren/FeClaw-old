"""
Network isolation management for FeClaw sandbox.

Provides NetworkIsolationManager to check whether the shared sandbox network
namespace is available and provide the command prefix for bwrap to join it.

Design: all root-privileged setup is handled externally by the systemd oneshot
service (scripts/init_sandbox_netns.sh). This module only checks netns existence
and provides the shell prefix — it never attempts to create anything.
"""

import os
import logging
import subprocess

logger = logging.getLogger(__name__)

NETNS_NAME = "feclaw-sandbox"
CLEANUP_SCRIPT = "scripts/cleanup_sandbox_netns.sh"


class NetworkIsolationManager:
    """Manages sandbox network namespace access.

    Does NOT create netns or iptables rules. That is handled by the
    systemd oneshot service at boot time. This class only checks if the
    netns is available and provides the command prefix to enter it.
    """

    @classmethod
    def check(cls) -> bool:
        """Check if the sandbox netns exists.

        Returns True if feclaw-sandbox netns is available.
        This is the ONLY runtime action — no init attempts.
        """
        try:
            result = subprocess.run(
                ["ip", "netns", "list"],
                capture_output=True, text=True, timeout=5,
            )
            available = NETNS_NAME in result.stdout
            if available:
                logger.info("Sandbox netns '%s' is available", NETNS_NAME)
            else:
                logger.warning("Sandbox netns '%s' not found", NETNS_NAME)
            return available
        except Exception as e:
            logger.warning("Failed to check netns availability: %s", e)
            return False

    @classmethod
    def get_netns_prefix(cls) -> list:
        """Return the command prefix to enter the sandbox netns via sudo.

        Returns a list to prepend before bwrap command arguments.
        sudoers must pre-authorize the exact pattern:
            lch ALL=(root) NOPASSWD: /usr/bin/ip netns exec feclaw-sandbox /usr/bin/bwrap *
        """
        return ["sudo", "-n", "ip", "netns", "exec", NETNS_NAME]

    @classmethod
    def cleanup(cls) -> None:
        """Run the cleanup shell script to tear down netns and iptables rules."""
        script_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            CLEANUP_SCRIPT,
        )
        try:
            subprocess.run(
                ["sudo", "-n", "bash", script_path],
                capture_output=True, text=True, timeout=30,
            )
            logger.info("Sandbox netns cleanup completed")
        except Exception as e:
            logger.warning("Sandbox netns cleanup failed: %s", e)
