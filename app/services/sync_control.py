"""Điều khiển chung cho job engine đồng bộ (ADMIN05C).

Gồm 2 nhóm chức năng thuần, không phụ thuộc FastAPI:

1. **Khóa có thời hạn trong DB** (``sync_control_locks``) — 1 cơ chế chống chạy
   trùng duy nhất cho scheduler, worker, cron và tiến trình phụ trên nhiều VPS
   (không cần Redis). Hết hạn tự động ⇒ tiến trình chết không treo khóa.
2. **Checkpoint hợp tác** (cooperative cancellation) — các script đồng bộ dài
   gọi ``tick()`` ở mỗi vòng lặp để: (a) nhận yêu cầu hủy của Admin,
   (b) dừng đúng hạn ``timeout_seconds``, (c) gia hạn lease (nên lease không
   hết hạn khi 1 đơn vị chạy lâu), (d) báo tiến độ trung gian.

Không ghi secret; không dùng thread nền ⇒ an toàn khi chạy trong uvicorn/worker.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Callable, Iterator

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.services.data_sync_common import table_exists, utcnow

logger = logging.getLogger(__name__)

#: Bảng khóa điều phối (migration 0008).
LOCK_TABLE = "sync_control_locks"


class JobAbort(RuntimeError):
    """Base: dừng job an toàn giữa các đơn vị/bước (không kill process)."""


class JobCancelled(JobAbort):
    """Admin đã yêu cầu hủy job."""


class JobTimeout(JobAbort):
    """Job vượt quá ``timeout_seconds``."""


class LeaseLost(JobAbort):
    """Worker không còn giữ lease (worker khác đã nhận job hoặc lease bị thu hồi)."""


# --------------------------------------------------------------- DB locks
def acquire_lock(
    db: Session,
    name: str,
    owner: str,
    *,
    ttl_seconds: int = 60,
    notes: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Thử giành khóa ``name`` cho ``owner`` (có thời hạn). Trả ``True`` nếu thắng."""
    if not table_exists(db, LOCK_TABLE):
        # Chưa chạy migration 0008 ⇒ không chặn luồng cũ, chỉ log cảnh báo.
        logger.warning("Chưa có bảng %s — bỏ qua khóa %s", LOCK_TABLE, name)
        return True
    current = (now or utcnow()).replace(tzinfo=None)
    expires = current + timedelta(seconds=max(5, int(ttl_seconds)))
    params = {
        "name": str(name)[:64],
        "owner": str(owner)[:128],
        "now": current,
        "expires": expires,
        "notes": (notes or None) and str(notes)[:255],
    }
    try:
        result = db.execute(
            text(
                "UPDATE sync_control_locks SET owner = :owner, acquired_at = :now, "
                "expires_at = :expires, notes = :notes "
                "WHERE name = :name AND (expires_at < :now OR owner = :owner)"
            ),
            params,
        )
        if int(result.rowcount or 0) == 1:
            db.commit()
            return True
        existing = db.execute(
            text("SELECT owner FROM sync_control_locks WHERE name = :name"),
            {"name": params["name"]},
        ).first()
        db.rollback()
        if existing is not None:
            return False
        try:
            db.execute(
                text(
                    "INSERT INTO sync_control_locks (name, owner, acquired_at, "
                    "expires_at, notes) VALUES (:name, :owner, :now, :expires, :notes)"
                ),
                params,
            )
            db.commit()
            return True
        except IntegrityError:
            db.rollback()
            return False
    except SQLAlchemyError as exc:  # noqa: BLE001 — lỗi khóa không làm chết job
        db.rollback()
        logger.warning("Không giành được khóa %s: %s", name, type(exc).__name__)
        return False


def release_lock(db: Session, name: str, owner: str) -> bool:
    """Nhả khóa nếu đúng chủ sở hữu (không nhả khóa của tiến trình khác)."""
    if not table_exists(db, LOCK_TABLE):
        return False
    try:
        result = db.execute(
            text("DELETE FROM sync_control_locks WHERE name = :name AND owner = :owner"),
            {"name": str(name)[:64], "owner": str(owner)[:128]},
        )
        db.commit()
        return int(result.rowcount or 0) == 1
    except SQLAlchemyError:
        db.rollback()
        return False


def lock_holder(db: Session, name: str, *, now: datetime | None = None) -> str | None:
    """Chủ sở hữu còn hiệu lực của khóa (``None`` nếu trống/hết hạn)."""
    if not table_exists(db, LOCK_TABLE):
        return None
    current = (now or utcnow()).replace(tzinfo=None)
    row = db.execute(
        text(
            "SELECT owner FROM sync_control_locks WHERE name = :name AND expires_at >= :now"
        ),
        {"name": str(name)[:64], "now": current},
    ).first()
    return str(row[0]) if row else None


@contextmanager
def db_lock(
    db: Session,
    name: str,
    owner: str,
    *,
    ttl_seconds: int = 60,
) -> Iterator[bool]:
    """``with db_lock(...) as ok:`` — tự nhả khóa khi ra khỏi block."""
    acquired = acquire_lock(db, name, owner, ttl_seconds=ttl_seconds)
    try:
        yield acquired
    finally:
        if acquired:
            release_lock(db, name, owner)


# ---------------------------------------------------- Cooperative checkpoint
class SyncCheckpoint:
    """Điểm kiểm tra hợp tác cho tác vụ dài (gọi ``tick()`` trong vòng lặp).

    ``on_tick`` là callback do worker truyền vào: gia hạn lease + đọc cờ hủy.
    Callback trả về ``"cancel"`` / ``"lease_lost"`` / ``"timeout"`` / ``None``.
    """

    def __init__(
        self,
        *,
        job_id: int | None = None,
        on_tick: Callable[[], str | None] | None = None,
        deadline: float | None = None,
        clock: Callable[[], float] | None = None,
        min_interval_seconds: float = 0.0,
    ) -> None:
        self.job_id = job_id
        self._on_tick = on_tick
        self.deadline = deadline
        self._clock = clock or _monotonic
        self._min_interval = max(0.0, float(min_interval_seconds))
        self._last_tick = 0.0
        self.stage: str | None = None
        self.current: int = 0
        self.total: int = 0
        self.ticks = 0

    def set_progress(self, current: int, total: int, stage: str | None = None) -> None:
        self.current = int(current or 0)
        self.total = int(total or 0)
        if stage:
            self.stage = str(stage)[:255]

    def check_timeout(self) -> None:
        if self.deadline is not None and self._clock() > float(self.deadline):
            raise JobTimeout("Job vượt quá thời gian xử lý cho phép.")

    def tick(self, *, force: bool = False) -> None:
        """Kiểm tra hủy/timeout/lease; gọi thường xuyên trong vòng lặp dài."""
        self.ticks += 1
        self.check_timeout()
        if self._on_tick is None:
            return
        now = self._clock()
        if not force and self._min_interval and (now - self._last_tick) < self._min_interval:
            return
        self._last_tick = now
        action = self._on_tick()
        if action == "cancel":
            raise JobCancelled("Đã hủy theo yêu cầu quản trị viên.")
        if action == "lease_lost":
            raise LeaseLost("Worker không còn giữ lease của job.")
        if action == "timeout":
            raise JobTimeout("Job vượt quá thời gian xử lý cho phép.")

    def __call__(self) -> None:
        """Cho phép truyền checkpoint như 1 callable ``should_cancel``."""
        self.tick()


def _monotonic() -> float:
    import time as _time

    return _time.monotonic()


_active_lock = threading.Lock()
_active_checkpoint: SyncCheckpoint | None = None


def current_checkpoint() -> SyncCheckpoint | None:
    """Checkpoint đang kích hoạt trong luồng hiện tại (nếu có)."""
    return _active_checkpoint


@contextmanager
def install_checkpoint(checkpoint: SyncCheckpoint | None) -> Iterator[SyncCheckpoint | None]:
    """Kích hoạt checkpoint toàn cục để script hiện có gọi ``tick()``."""
    global _active_checkpoint
    with _active_lock:
        previous = _active_checkpoint
        _active_checkpoint = checkpoint
    try:
        yield checkpoint
    finally:
        with _active_lock:
            _active_checkpoint = previous


def tick() -> None:
    """Gọi từ vòng lặp của script đồng bộ dài (không làm gì nếu chưa cài)."""
    checkpoint = current_checkpoint()
    if checkpoint is not None:
        checkpoint.tick()


def checkpoint_stats() -> dict[str, Any]:
    checkpoint = current_checkpoint()
    if checkpoint is None:
        return {}
    return {
        "job_id": checkpoint.job_id,
        "ticks": checkpoint.ticks,
        "stage": checkpoint.stage,
        "current": checkpoint.current,
        "total": checkpoint.total,
    }


__all__ = [
    "JobAbort",
    "JobCancelled",
    "JobTimeout",
    "LOCK_TABLE",
    "LeaseLost",
    "SyncCheckpoint",
    "acquire_lock",
    "checkpoint_stats",
    "current_checkpoint",
    "db_lock",
    "install_checkpoint",
    "lock_holder",
    "release_lock",
    "tick",
]
