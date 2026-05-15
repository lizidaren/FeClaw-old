#!/usr/bin/env python3
"""
独立 FUSE 挂载测试 - 不依赖 FeClaw 主服务
"""
import os
import sys
import time

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.vfs_fuse_daemon import start_fuse_background, unmount_fuse
from services.virtual_filesystem import VirtualFileSystem

MOUNT_DIR = "/mnt/feclaw-test"
TEST_DIR = "/mnt/feclaw-test/workspace"


def main():
    print("FUSE test starting...")

    vfs = VirtualFileSystem()

    # 清理旧的挂载
    try:
        unmount_fuse(MOUNT_DIR)
    except Exception:
        pass

    os.makedirs(MOUNT_DIR, exist_ok=True)
    thread = start_fuse_background(vfs, MOUNT_DIR, 60)
    time.sleep(2)  # 等待挂载完成

    print(f"FUSE mount at {MOUNT_DIR}")

    # 测试 1: ls
    print("\nTest 1: ls")
    os.system(f"ls {MOUNT_DIR}")

    # 测试 2: 列出 workspace
    print("\nTest 2: ls workspace")
    os.system(f"ls {TEST_DIR}")

    # 测试 3: touch + stat
    print("\nTest 3: create file")
    vfs.touch("/workspace/fuse-test.txt")
    os.system(f"ls -la {TEST_DIR}/fuse-test.txt")

    # 测试 4: write + read
    print("\nTest 4: write and read")
    vfs.echo("Hello from FUSE!", "/workspace/fuse-test.txt")
    os.system(f"cat {TEST_DIR}/fuse-test.txt")

    # 测试 5: mkdir + rmdir
    print("\nTest 5: mkdir + rmdir")
    try:
        os.mkdir(f"{TEST_DIR}/fusetestdir")
        print(f"mkdir: {TEST_DIR}/fusetestdir")
        os.rmdir(f"{TEST_DIR}/fusetestdir")
        print(f"rmdir: {TEST_DIR}/fusetestdir")
    except Exception as e:
        print(f"mkdir/rmdir failed: {e}")

    # 测试 6: rm
    print("\nTest 6: rm file")
    try:
        os.remove(f"{TEST_DIR}/fuse-test.txt")
        print("rm: fuse-test.txt")
    except Exception as e:
        print(f"rm failed: {e}")

    # 清理
    print(f"\nUnmounting {MOUNT_DIR}...")
    unmount_fuse(MOUNT_DIR)
    print("Done!")


if __name__ == "__main__":
    main()
