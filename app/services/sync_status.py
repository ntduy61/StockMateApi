"""Ghi nhận trạng thái đồng bộ vào ``sync_logs`` (Phase 02D / Task 08/15).

Mục tiêu:
- Có "last successful sync" và số bản ghi/thất bại cho monitoring.
- Không che giấu lỗi: job lỗi ⇒ row ``failed`` + re-raise.
- Không log secret/token; error_message chỉ là mô tả ngắn đã cắt.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterator

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models.models import SyncLog

logger = logging.getLogger(__name__)


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class SyncReporter:
    records_affected: int = 0
    failed: int = 0
    notes: dict = field(default_factory=dict)

    def set(self, records: int = 0, failed: int = 0, **notes) -> None:
        self.records_affected = int(records)
        self.failed = int(failed)
        self.notes.update(notes)


@contextmanager
def sync_run(
    task_name: str,
    *,
    symbol: str | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> Iterator[SyncReporter]:
    """Context manager ghi ``sync_logs`` running → success/failed."""
    if session_factory is None:
        from app.db.database import SessionLocal

        session_factory = SessionLocal

    db = session_factory()
    reporter = SyncReporter()
    row: SyncLog | None = None
    try:
        row = SyncLog(
            task_name=task_name,
            symbol=symbol,
            started_at=utcnow_naive(),
            status="running",
            records_affected=0,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Không ghi được sync_logs (task=%s): %s", task_name, type(exc).__name__
        )
        db.rollback()
        row = None

    try:
        yield reporter
    except Exception as exc:
        if row is not None:
            try:
                row.status = "failed"
                row.finished_at = utcnow_naive()
                row.records_affected = reporter.records_affected
                row.error_message = f"{type(exc).__name__}: {str(exc)[:400]}"
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.warning("Không cập nhật được sync_logs failed task=%s", task_name)
        raise
    else:
        if row is not None:
            try:
                row.status = "success"
                row.finished_at = utcnow_naive()
                row.records_affected = reporter.records_affected
                if reporter.failed:
                    row.error_message = f"failed_items={reporter.failed}"[:400]
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.warning("Không cập nhật được sync_logs success task=%s", task_name)
    finally:
        db.close()


def last_successful_sync(db: Session, task_name: str) -> SyncLog | None:
    return db.execute(
        select(SyncLog)
        .where(SyncLog.task_name == task_name, SyncLog.status == "success")
        .order_by(desc(SyncLog.finished_at), desc(SyncLog.id))
        .limit(1)
    ).scalars().first()


def recent_sync_logs(db: Session, limit: int = 20) -> list[SyncLog]:
    return list(
        db.execute(
            select(SyncLog).order_by(desc(SyncLog.id)).limit(max(1, limit))
        ).scalars().all()
    )


__all__ = [
    "SyncReporter",
    "last_successful_sync",
    "recent_sync_logs",
    "sync_run",
    "utcnow_naive",
]
