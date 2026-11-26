"""跨平台文件锁 shim：POSIX 用 fcntl.flock，Windows 用 msvcrt.locking。

X1 Windows 桥首装实证（2026-11-26）：runtime_config/worktree 直接
import fcntl 在 Windows 上 ModuleNotFoundError。语义对齐：排他锁、
阻塞等待、显式解锁；Windows 的 msvcrt.locking 锁文件首字节区间，
语义足够覆盖"单写者防并发覆盖"场景。
"""
from __future__ import annotations

import os

try:  # POSIX
    import fcntl

    def lock_exclusive(f) -> None:
        fcntl.flock(f, fcntl.LOCK_EX)

    def unlock(f) -> None:
        fcntl.flock(f, fcntl.LOCK_UN)

    def lock_exclusive_fd(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def unlock_fd(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

except ImportError:  # Windows
    import msvcrt

    def lock_exclusive(f) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)

    def unlock(f) -> None:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass

    def lock_exclusive_fd(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

    def unlock_fd(fd: int) -> None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
