# app/scripts/check_news_notifications.py
"""Gửi push tin tức cho user theo watchlist (Phase 02D + Phase 02E).

Phase 02D:
- `FIND_IN_SET` → so khớp symbol trực tiếp.
- INNER JOIN notification_settings → LEFT JOIN + COALESCE.
- Dedup bằng UNIQUE (user_id, news_id) + INSERT IGNORE **trước khi** gửi.
- Bỏ qua tin cũ hơn `NEWS_NOTIFICATION_MAX_AGE_HOURS` (không gửi lại sau restart).

Phase 02E (Task 05–06):
- **Không xoá log khi push lỗi** (trước đây xoá ⇒ có thể gửi lại vô hạn).
  Log giữ trạng thái ``pending/processing/sent/failed`` + ``attempts`` và
  ``next_retry_at``; job retry riêng xử lý có giới hạn ``PUSH_MAX_ATTEMPTS``.
- Lưu ticket Expo (``ticket_id``) để job receipt xử lý ``DeviceNotRegistered``
  đến muộn. Không log token, không gửi push thật khi test.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.core.config import get_settings
from app.db.database import get_db
from app.services.push_service import send_push_result

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

MAX_DEVICES_PER_USER = 10
LOG_PENDING = "pending"
LOG_PROCESSING = "processing"
LOG_SENT = "sent"
LOG_FAILED = "failed"


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_dt(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def _news_is_too_old(published_at, max_age_hours: int) -> bool:
    parsed = _parse_dt(published_at)
    if parsed is None:
        return True
    return parsed < _utcnow_naive() - timedelta(hours=max_age_hours)


def _claim_log(db, log_id: int) -> bool:
    """Giành quyền xử lý log (lease) — tránh 2 cron gửi cùng lúc."""
    settings = get_settings()
    now = _utcnow_naive()
    result = db.execute(
        text(
            """
            UPDATE news_push_logs
            SET status = :processing,
                attempts = attempts + 1,
                next_retry_at = :lease
            WHERE id = :id
              AND attempts < :max_attempts
              AND (
                    status IN (:pending, :failed)
                    OR (status = :processing
                        AND (next_retry_at IS NULL OR next_retry_at < :now))
              )
            """
        ),
        {
            "processing": LOG_PROCESSING,
            "lease": now
            + timedelta(minutes=settings.PUSH_PROCESSING_LEASE_MINUTES),
            "id": int(log_id),
            "max_attempts": settings.PUSH_MAX_ATTEMPTS,
            "pending": LOG_PENDING,
            "failed": LOG_FAILED,
            "now": now,
        },
    )
    if result.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    return True


def _push_to_devices(db, user_id: int, title: str, message: str, data: dict):
    """Gửi tới thiết bị active; trả (tickets, failed_count, retryable)."""
    devices = db.execute(
        text(
            """
            SELECT expo_push_token
            FROM push_devices
            WHERE user_id = :user_id
              AND is_active = 1
              AND expo_push_token IS NOT NULL
              AND expo_push_token != ''
            LIMIT :max_devices
            """
        ),
        {"user_id": user_id, "max_devices": MAX_DEVICES_PER_USER},
    ).mappings().all()

    tickets: list[str] = []
    success = 0
    failed = 0
    retryable = False
    for device in devices:
        token = device["expo_push_token"]
        result = send_push_result(
            token=token, title=title, message=message, data=data
        )
        if result.ok:
            success += 1
            if result.ticket_id:
                tickets.append(result.ticket_id)
            db.execute(
                text(
                    """
                    UPDATE push_devices
                    SET last_ticket_id = :ticket, last_seen_at = :now
                    WHERE expo_push_token = :token
                    """
                ),
                {"ticket": result.ticket_id, "now": _utcnow_naive(), "token": token},
            )
            db.commit()
            continue

        failed += 1
        retryable = retryable or bool(result.retryable)
        if result.error_code in ("DeviceNotRegistered", "InvalidToken"):
            db.execute(
                text(
                    """
                    UPDATE push_devices
                    SET is_active = 0, updated_at = :now
                    WHERE expo_push_token = :token
                    """
                ),
                {"now": _utcnow_naive(), "token": token},
            )
            db.commit()

    return tickets, success, failed, retryable


def _finish_log(
    db,
    log_id: int,
    tickets: list[str],
    success: int,
    failed: int,
    retryable: bool,
):
    """Cập nhật trạng thái log sau khi gửi (không xoá log ⇒ retry có giới hạn)."""
    settings = get_settings()
    row = db.execute(
        text("SELECT attempts FROM news_push_logs WHERE id = :id"),
        {"id": int(log_id)},
    ).mappings().first()
    attempts = int(row["attempts"]) if row and row["attempts"] else 0

    if success > 0:
        db.execute(
            text(
                """
                UPDATE news_push_logs
                SET status = :sent,
                    pushed_at = :now,
                    next_retry_at = NULL,
                    ticket_id = COALESCE(:ticket, ticket_id),
                    receipt_status = CASE
                        WHEN :ticket IS NULL THEN receipt_status
                        ELSE 'pending'
                    END
                WHERE id = :id
                """
            ),
            {
                "sent": LOG_SENT,
                "now": _utcnow_naive(),
                "ticket": tickets[0] if tickets else None,
                "id": int(log_id),
            },
        )
        db.commit()
        return LOG_SENT

    schedule = retryable and attempts < settings.PUSH_MAX_ATTEMPTS
    next_retry = None
    if schedule:
        backoff = max(1, settings.PUSH_RETRY_BACKOFF_MINUTES) * max(1, attempts)
        next_retry = _utcnow_naive() + timedelta(minutes=backoff)

    db.execute(
        text(
            """
            UPDATE news_push_logs
            SET status = :failed,
                next_retry_at = :next_retry
            WHERE id = :id
            """
        ),
        {"failed": LOG_FAILED, "next_retry": next_retry, "id": int(log_id)},
    )
    db.commit()
    return LOG_FAILED


def send_news_notification(
    news_id: int, *, dry_run: bool = False, session_factory=None
) -> dict:
    """Gửi thông báo cho 1 tin. Trả thống kê để job runner ghi sync_logs."""

    settings = get_settings()
    db = session_factory() if session_factory is not None else next(get_db())
    stats = {
        "news_id": news_id,
        "users": 0,
        "sent": 0,
        "failed": 0,
        "skipped": 0,
    }

    try:
        news = db.execute(
            text(
                """
                SELECT id, stock_symbol, title, summary, published_at
                FROM news
                WHERE id = :news_id
                """
            ),
            {"news_id": news_id},
        ).mappings().first()

        if not news:
            logging.warning("Không tìm thấy news_id=%s", news_id)
            return stats

        symbol = news["stock_symbol"]
        if not symbol:
            logging.info("Tin %s không có mã cổ phiếu liên quan", news_id)
            return stats

        if _news_is_too_old(
            news["published_at"], settings.NEWS_NOTIFICATION_MAX_AGE_HOURS
        ):
            logging.info(
                "Bỏ qua tin %s vì cũ hơn %s giờ",
                news_id,
                settings.NEWS_NOTIFICATION_MAX_AGE_HOURS,
            )
            stats["skipped"] += 1
            return stats

        title = f"Tin mới về {symbol.upper()}"
        message = news["title"] or "Có tin tức mới"
        payload = {"type": "news", "news_id": news_id, "symbol": symbol}

        users = db.execute(
            text(
                """
                SELECT DISTINCT w.user_id
                FROM watchlists w
                INNER JOIN stocks s ON s.id = w.stock_id
                LEFT JOIN notification_settings ns ON ns.user_id = w.user_id
                WHERE s.symbol = :symbol
                  AND COALESCE(ns.watchlist_notification, 1) = 1
                ORDER BY w.user_id
                LIMIT :max_users
                """
            ),
            {
                "symbol": symbol,
                "max_users": settings.NEWS_NOTIFICATION_MAX_USERS,
            },
        ).mappings().all()

        stats["users"] = len(users)
        logging.info(
            "Tin %s - %s - có %s người theo dõi", news_id, symbol, len(users)
        )

        for user in users:
            user_id = user["user_id"]

            if dry_run:
                stats["skipped"] += 1
                continue

            # Dedup nguyên tử: job khác đã ghi log ⇒ bỏ qua.
            inserted = db.execute(
                text(
                    """
                    INSERT IGNORE INTO news_push_logs
                        (user_id, news_id, status, attempts)
                    VALUES (:user_id, :news_id, :pending, 0)
                    """
                ),
                {"user_id": user_id, "news_id": news_id, "pending": LOG_PENDING},
            )
            if inserted.rowcount != 1:
                db.rollback()
                stats["skipped"] += 1
                continue
            log_id = inserted.lastrowid
            db.commit()

            if not _claim_log(db, log_id):
                stats["skipped"] += 1
                continue

            tickets, success, failed, retryable = _push_to_devices(
                db, user_id, title, message, payload
            )
            status = _finish_log(db, log_id, tickets, success, failed, retryable)
            if status == LOG_SENT:
                stats["sent"] += 1
                logging.info("Đã gửi tin %s cho user_id=%s", news_id, user_id)
            else:
                stats["failed"] += failed or 1

    except Exception:
        db.rollback()
        logging.exception("Lỗi gửi thông báo news_id=%s", news_id)
        raise

    finally:
        db.close()

    return stats


def retry_news_notifications(*, limit: int = 50, session_factory=None) -> dict:
    """Retry các log tin tức ``pending``/``failed`` còn lượt (có giới hạn)."""
    settings = get_settings()
    db = session_factory() if session_factory is not None else next(get_db())
    totals = {"checked": 0, "sent": 0, "failed": 0, "expired": 0}
    try:
        rows = db.execute(
            text(
                """
                SELECT l.id AS log_id, l.user_id, l.news_id,
                       n.stock_symbol, n.title, n.published_at
                FROM news_push_logs l
                INNER JOIN news n ON n.id = l.news_id
                WHERE l.status IN (:pending, :failed)
                  AND l.attempts < :max_attempts
                  AND (l.next_retry_at IS NULL OR l.next_retry_at <= :now)
                ORDER BY l.id ASC
                LIMIT :limit
                """
            ),
            {
                "pending": LOG_PENDING,
                "failed": LOG_FAILED,
                "max_attempts": settings.PUSH_MAX_ATTEMPTS,
                "now": _utcnow_naive(),
                "limit": max(1, int(limit)),
            },
        ).mappings().all()
        totals["checked"] = len(rows)

        for row in rows:
            if _news_is_too_old(
                row["published_at"], settings.NEWS_NOTIFICATION_MAX_AGE_HOURS
            ):
                db.execute(
                    text(
                        """
                        UPDATE news_push_logs
                        SET status = :failed, next_retry_at = NULL
                        WHERE id = :id
                        """
                    ),
                    {"failed": LOG_FAILED, "id": row["log_id"]},
                )
                db.commit()
                totals["expired"] += 1
                continue

            if not _claim_log(db, row["log_id"]):
                continue

            symbol = row["stock_symbol"] or ""
            title = f"Tin mới về {symbol.upper()}" if symbol else "Tin tức mới"
            message = row["title"] or "Có tin tức mới"
            payload = {
                "type": "news",
                "news_id": row["news_id"],
                "symbol": symbol,
            }
            tickets, success, failed, retryable = _push_to_devices(
                db, row["user_id"], title, message, payload
            )
            status = _finish_log(
                db, row["log_id"], tickets, success, failed, retryable
            )
            if status == LOG_SENT:
                totals["sent"] += 1
            else:
                totals["failed"] += 1
    except Exception:
        db.rollback()
        logging.exception("Lỗi retry thông báo tin tức")
        raise
    finally:
        db.close()

    totals["records_affected"] = totals["sent"]
    return totals


def run_news_notifications(
    *, dry_run: bool = False, limit: int = 50, session_factory=None
) -> dict:
    """Xử lý các tin gần đây chưa gửi (dùng cho job_runner)."""
    settings = get_settings()
    db = session_factory() if session_factory is not None else next(get_db())
    try:
        rows = db.execute(
            text(
                """
                SELECT id
                FROM news
                WHERE stock_symbol IS NOT NULL
                  AND published_at >= :cutoff
                ORDER BY published_at DESC, id DESC
                LIMIT :limit
                """
            ),
            {
                "cutoff": _utcnow_naive()
                - timedelta(hours=settings.NEWS_NOTIFICATION_MAX_AGE_HOURS),
                "limit": max(1, int(limit)),
            },
        ).mappings().all()
        news_ids = [row["id"] for row in rows]
    finally:
        db.close()

    totals = {"news": 0, "sent": 0, "failed": 0, "skipped": 0}
    for news_id in news_ids:
        stats = send_news_notification(
            news_id, dry_run=dry_run, session_factory=session_factory
        )
        totals["news"] += 1
        totals["sent"] += stats["sent"]
        totals["failed"] += stats["failed"]
        totals["skipped"] += stats["skipped"]

    totals["records_affected"] = totals["sent"]
    return totals


def cleanup_news_push_logs(
    *, retention_days: int | None = None, session_factory=None
) -> int:
    """Dọn `news_push_logs` cũ hơn retention (0 = không dọn)."""
    settings = get_settings()
    days = (
        settings.NEWS_PUSH_LOG_RETENTION_DAYS
        if retention_days is None
        else retention_days
    )
    if days <= 0:
        return 0
    db = session_factory() if session_factory is not None else next(get_db())
    try:
        result = db.execute(
            text(
                """
                DELETE FROM news_push_logs
                WHERE pushed_at < :cutoff
                """
            ),
            {"cutoff": _utcnow_naive() - timedelta(days=days)},
        )
        db.commit()
        return int(result.rowcount or 0)
    finally:
        db.close()


def cleanup_news_push_receipts(
    *, retention_days: int | None = None, session_factory=None
) -> int:
    """Xoá ticket id cũ (không còn cần tra receipt) khỏi news_push_logs."""
    settings = get_settings()
    days = (
        settings.PUSH_RECEIPT_RETENTION_DAYS
        if retention_days is None
        else retention_days
    )
    if days <= 0:
        return 0
    db = session_factory() if session_factory is not None else next(get_db())
    try:
        result = db.execute(
            text(
                """
                UPDATE news_push_logs
                SET ticket_id = NULL
                WHERE status = :sent
                  AND pushed_at < :cutoff
                  AND ticket_id IS NOT NULL
                """
            ),
            {
                "sent": LOG_SENT,
                "cutoff": _utcnow_naive() - timedelta(days=days),
            },
        )
        db.commit()
        return int(result.rowcount or 0)
    finally:
        db.close()


__all__ = [
    "LOG_FAILED",
    "LOG_PENDING",
    "LOG_SENT",
    "cleanup_news_push_logs",
    "cleanup_news_push_receipts",
    "retry_news_notifications",
    "run_news_notifications",
    "send_news_notification",
]
