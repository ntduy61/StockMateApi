"""Khoá file cho cron job — chống chạy chồng (Phase 02D / Task 09).

- POSIX: ``fcntl.flock(LOCK_EX | LOCK_NB)``.
- Windows: ``msvcrt.locking(LK_NBLCK)`` (dùng cho dev/test local).
- Khoá được nhả tự động khi process chết ⇒ không cần xoá lock thủ công.
- File lock còn lại sau crash là vô hại; lần chạy sau vẫn lấy được khoá.
- Không ghi secret vào lock file (chỉ PID + thời gian bắt đầu).
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_IS_WINDOWS = os.name == "nt"


class JobLockError(RuntimeError):
    pass


class JobLock:
    """Khoá độc quyền theo tên job (non-blocking mặc định)."""

    def __init__(self, lock_dir: str | os.PathLike, name: str) -> None:
        if not name or any(ch in str(name) for ch in ("/", "\\", "..")):
            raise JobLockError("Tên job lock không hợp lệ")
        self.lock_dir = Path(lock_dir)
        self.name = name
        self.path = self.lock_dir / f"{name}.lock"
        self._handle = None
        self._acquired = False

    @property
    def acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> bool:
        if self._acquired:
            return True
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if _IS_WINDOWS:
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False

        self._handle = handle
        self._acquired = True
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(
                f"pid={os.getpid()} started_at={time.time():.0f}\n".encode("utf-8")
            )
            handle.flush()
        except OSError:
            # Ghi metadata lỗi không làm mất khoá.
            logger.debug("Không ghi được metadata lock %s", self.name)
        return True

    def release(self) -> None:
        if not self._acquired or self._handle is None:
            return
        try:
            if _IS_WINDOWS:
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            logger.debug("Không nhả được lock %s (process vẫn kết thúc an toàn)", self.name)
        finally:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
            self._acquired = False

    def __enter__(self) -> "JobLock":
        if not self.acquire():
            raise JobLockError(f"Job {self.name} đang chạy ở process khác")
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False


__all__ = ["JobLock", "JobLockError"]
