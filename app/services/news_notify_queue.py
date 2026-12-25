"""Hàng đợi thông báo tin tức bền vững (ADMIN05A / TASK 03).

Vấn đề cũ: ``sync_news`` ghi tin mới rồi mới gọi ``notify_new_news`` sau commit
⇒ nếu tiến trình chết giữa hai bước, tin mới **không bao giờ** được thông báo.

Giải pháp: mỗi tin **mới** được chèn một dòng ``news_notify_queue`` trong
**cùng transaction** với ``INSERT INTO news`` (xem
``news_ingest.ingest_news_item``). Worker độc lập xử lý hàng đợi:

- ``pending`` → ``processing`` (lease bằng ``next_retry_at``) → ``done``.
- Lỗi khi fan-out ⇒ ``pending`` + backoff, tối đa ``NEWS_NOTIFY_QUEUE_MAX_ATTEMPTS``
  lần rồi ``failed`` (không thử vô hạn).
- Tin đã cũ hơn ``NEWS_NOTIFICATION_MAX_AGE_HOURS`` ⇒ ``skipped`` (không phát hàng
  loạt dữ liệu lịch sử).
- Mỗi người dùng vẫn được dedupe nguyên tử bằng ``news_push_logs (user_id, news_id)``
  UNIQUE + ``INSERT IGNORE`` trong ``check_news_notifications`` ⇒ chạy lại worker
  hoặc chạy 2 tiến trình **không tạo thông báo trùng**.
- Trạng thái **gửi tới Expo** nằm ở ``news_push_logs.status``
  (``pending/processing/sent/failed``); trạng thái **nhận trên thiết bị** nằm ở
  ``news_push_logs.receipt_status`` (``pending/ok/error``, cập nhật bởi job
  ``check_push_receipts``) — hai trạng thái tách biệt.
- Thiết lập thông báo của người dùng (``notification_settings``) do
  ``send_news_notification`` áp dụng như trước — worker không thay đổi.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging

from sqlalchemy import text

from app.core.config import get_settings
from app.services.news_ingest import (
    QUEUE_STATUS_DONE,
    QUEUE_STATUS_FAILED,
    QUEUE_STATUS_PENDING,
    QUEUE_STATUS_PROCESSING,
    QUEUE_STATUS_SKIPPED,
    is_recent_news,
    utcnow_naive,
)

logger = logging.getLogger(__name__)


def queue_stats(db) -> dict[str, int]:
    """Thống kê hàng đợi theo trạng thái (dùng cho heartbeat/ops)."""
    rows = db.execute(
        text(
            "SELECT status, COUNT(*) AS total FROM news_notify_queue "
            "GROUP BY status"
        )
    ).mappings().all()
    stats = {
        QUEUE_STATUS_PENDING: 0,
        QUEUE_STATUS_PROCESSING: 0,
        QUEUE_STATUS_DONE: 0,
        QUEUE_STATUS_FAILED: 0,
        QUEUE_STATUS_SKIPPED: 0,
    }
    for row in rows:
        key = str(row["status"])
        stats[key] = int(row["total"] or 0)
    stats["total"] = sum(
        value for key, value in stats.items() if key != "total"
    )
    return stats


def _claim(db, row_id: int, now: datetime) -> bool:
    settings = get_settings()
    lease = now + timedelta(minutes=settings.NEWS_NOTIFY_QUEUE_LEASE_MINUTES)
    result = db.execute(
        text(
            """
            UPDATE news_notify_queue
            SET status = :processing,
                attempts = attempts + 1,
                next_retry_at = :lease,
                updated_at = :now
            WHERE id = :id
              AND attempts < :max_attempts
              AND (
                    (status IN (:pending, :failed)
                     AND (next_retry_at IS NULL OR next_retry_at <= :now))
                    OR (status = :processing
                        AND next_retry_at IS NOT NULL
                        AND next_retry_at < :now)
              )
            """
        ),
        {
            "processing": QUEUE_STATUS_PROCESSING,
            "pending": QUEUE_STATUS_PENDING,
            "failed": QUEUE_STATUS_FAILED,
            "lease": lease,
            "now": now,
            "id": int(row_id),
            "max_attempts": settings.NEWS_NOTIFY_QUEUE_MAX_ATTEMPTS,
        },
    )
    if result.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    return True


def _finish(
    db,
    row_id: int,
    status: str,
    *,
    now: datetime,
    last_error: str | None = None,
) -> None:
    db.execute(
        text(
            "UPDATE news_notify_queue SET status = :status, next_retry_at = NULL, "
            "last_error = :last_error, updated_at = :now WHERE id = :id"
        ),
        {
            "status": status,
            "last_error": (last_error or None) and str(last_error)[:255],
            "now": now,
            "id": int(row_id),
        },
    )
    db.commit()


def _reschedule(
    db,
    row_id: int,
    *,
    now: datetime,
    attempts: int,
    last_error: str,
) -> str:
    settings = get_settings()
    limit = settings.NEWS_NOTIFY_QUEUE_MAX_ATTEMPTS
    if attempts >= limit:
        _finish(
            db, row_id, QUEUE_STATUS_FAILED, now=now, last_error=last_error
        )
        return QUEUE_STATUS_FAILED
    backoff = max(1, settings.NEWS_NOTIFY_QUEUE_BACKOFF_MINUTES) * max(1, attempts)
    db.execute(
        text(
            "UPDATE news_notify_queue SET status = :status, next_retry_at = :next, "
            "last_error = :last_error, updated_at = :now WHERE id = :id"
        ),
        {
            "status": QUEUE_STATUS_PENDING,
            "next": now + timedelta(minutes=backoff),
            "last_error": str(last_error)[:255],
            "now": now,
            "id": int(row_id),
        },
    )
    db.commit()
    return QUEUE_STATUS_PENDING


def _default_notifier():
    from app.scripts.check_news_notifications import send_news_notification

    return send_news_notification


def process_news_notify_queue(
    *,
    limit: int = 20,
    session_factory=None,
    notifier=None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Xử lý các tin đang chờ trong hàng đợi thông báo bền vững."""
    settings = get_settings()
    from app.db.database import get_db

    db = session_factory() if session_factory is not None else next(get_db())
    send = notifier or _default_notifier()
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    totals = {"checked": 0, "done": 0, "skipped": 0, "retried": 0, "failed": 0}

    try:
        rows = db.execute(
            text(
                """
                SELECT id, news_id, status, attempts
                FROM news_notify_queue
                WHERE attempts < :max_attempts
                  AND (
                        (status IN (:pending, :failed)
                         AND (next_retry_at IS NULL OR next_retry_at <= :now))
                        OR (status = :processing
                            AND next_retry_at IS NOT NULL
                            AND next_retry_at < :now)
                  )
                ORDER BY id ASC
                LIMIT :limit
                """
            ),
            {
                "max_attempts": settings.NEWS_NOTIFY_QUEUE_MAX_ATTEMPTS,
                "pending": QUEUE_STATUS_PENDING,
                "failed": QUEUE_STATUS_FAILED,
                "processing": QUEUE_STATUS_PROCESSING,
                "now": stamp,
                "limit": max(1, int(limit)),
            },
        ).mappings().all()
        totals["checked"] = len(rows)

        for row in rows:
            row_id = int(row["id"])
            news_id = int(row["news_id"])
            if not _claim(db, row_id, stamp):
                continue
            attempts = int(row["attempts"] or 0) + 1

            news = db.execute(
                text("SELECT id, published_at FROM news WHERE id = :id"),
                {"id": news_id},
            ).mappings().first()
            if not news:
                _finish(
                    db,
                    row_id,
                    QUEUE_STATUS_SKIPPED,
                    now=stamp,
                    last_error="news_not_found",
                )
                totals["skipped"] += 1
                continue

            if not is_recent_news(
                news["published_at"],
                settings.NEWS_NOTIFICATION_MAX_AGE_HOURS,
                now=stamp,
            ):
                _finish(
                    db,
                    row_id,
                    QUEUE_STATUS_SKIPPED,
                    now=stamp,
                    last_error="news_too_old",
                )
                totals["skipped"] += 1
                continue

            try:
                stats = send(news_id, session_factory=session_factory)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Lỗi hàng đợi thông báo news_id=%s", news_id)
                status = _reschedule(
                    db,
                    row_id,
                    now=stamp,
                    attempts=attempts,
                    last_error=f"{type(exc).__name__}: {exc}",
                )
                if status == QUEUE_STATUS_FAILED:
                    totals["failed"] += 1
                else:
                    totals["retried"] += 1
                continue

            failed_users = int((stats or {}).get("failed") or 0)
            # Fan-out cho người dùng hoàn tất. Lỗi gửi tới từng thiết bị đã
            # nằm trong ``news_push_logs`` (có lease + retry riêng) ⇒ hàng đợi
            # không chạy lại fan-out để tránh gửi lặp; chỉ retry khi chính bước
            # fan-out ném lỗi.
            _finish(
                db,
                row_id,
                QUEUE_STATUS_DONE,
                now=stamp,
                last_error=(
                    f"device_push_failed={failed_users}" if failed_users else None
                ),
            )
            totals["done"] += 1
    except Exception:
        db.rollback()
        logger.exception("Lỗi xử lý hàng đợi thông báo tin tức")
        raise
    finally:
        db.close()

    totals["records_affected"] = totals["done"]
    return totals


def prune_news_notify_queue(
    *, retention_days: int = 30, session_factory=None
) -> int:
    """Dọn các dòng đã kết thúc (done/skipped/failed) quá hạn lưu giữ."""
    if retention_days <= 0:
        return 0
    from app.db.database import get_db

    db = session_factory() if session_factory is not None else next(get_db())
    try:
        cutoff = utcnow_naive() - timedelta(days=retention_days)
        result = db.execute(
            text(
                "DELETE FROM news_notify_queue "
                "WHERE status IN (:done, :skipped, :failed) "
                "AND updated_at IS NOT NULL AND updated_at < :cutoff"
            ),
            {
                "done": QUEUE_STATUS_DONE,
                "skipped": QUEUE_STATUS_SKIPPED,
                "failed": QUEUE_STATUS_FAILED,
                "cutoff": cutoff,
            },
        )
        db.commit()
        return int(result.rowcount or 0)
    finally:
        db.close()


__all__ = [
    "prune_news_notify_queue",
    "process_news_notify_queue",
    "queue_stats",
]
