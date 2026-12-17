"""Kiểm tra Expo push receipt theo batch (Phase 02E / Task 06).

Vì sao cần: ticket ``status=ok`` chỉ nghĩa là Expo **đã nhận** request. Token chết
(``DeviceNotRegistered``) thường chỉ xuất hiện trong **receipt** trả về sau đó vài
giây/phút. Nếu bỏ qua receipt, token chết vẫn bị gửi lại mỗi cron.

Cách làm:

1. Gom ticket đã lưu ở ``notifications.push_ticket_id`` và
   ``news_push_logs.ticket_id`` có ``receipt_status`` null/``pending``.
2. Gọi Expo ``getReceipts`` theo batch (mặc định 300 id/request).
3. ``status=ok`` ⇒ đánh dấu ``receipt_status='ok'``.
4. ``status=error`` + ``DeviceNotRegistered`` ⇒ vô hiệu hoá **đúng thiết bị** qua
   ``push_devices.last_ticket_id`` (không cần lưu token ở bảng khác).
5. Receipt chưa có ⇒ giữ ``pending`` để lần sau kiểm tra lại.

Không log token; chỉ log ticket (id do Expo sinh) và mã lỗi.
"""

from __future__ import annotations

import logging

from sqlalchemy import text

from app.core.config import get_settings
from app.db.database import get_db
from app.services.push_delivery import cleanup_delivery_receipts, utcnow_naive
from app.services.push_service import fetch_push_receipts

logger = logging.getLogger(__name__)

DEAD_TOKEN_ERRORS = {"DeviceNotRegistered", "InvalidToken"}


def _deactivate_by_ticket(db, ticket_id: str) -> int:
    result = db.execute(
        text(
            """
            UPDATE push_devices
            SET is_active = 0, updated_at = :now
            WHERE last_ticket_id = :ticket AND is_active = 1
            """
        ),
        {"now": utcnow_naive(), "ticket": ticket_id},
    )
    return int(result.rowcount or 0)


def check_push_receipts(*, limit: int | None = None, session_factory=None) -> dict:
    """Kiểm tra receipt cho cả notifications và news_push_logs."""
    settings = get_settings()
    batch = int(limit if limit is not None else settings.PUSH_RECEIPT_BATCH_SIZE)
    db = session_factory() if session_factory is not None else next(get_db())

    stats = {
        "notifications_checked": 0,
        "news_checked": 0,
        "receipts_ok": 0,
        "receipts_error": 0,
        "receipts_pending": 0,
        "tokens_deactivated": 0,
    }

    try:
        notification_rows = db.execute(
            text(
                """
                SELECT id, user_id, push_ticket_id
                FROM notifications
                WHERE push_ticket_id IS NOT NULL
                  AND push_ticket_id != ''
                  AND (push_receipt_status IS NULL
                       OR push_receipt_status = 'pending')
                ORDER BY id DESC
                LIMIT :limit
                """
            ),
            {"limit": batch},
        ).mappings().all()

        news_rows = db.execute(
            text(
                """
                SELECT id, user_id, ticket_id
                FROM news_push_logs
                WHERE ticket_id IS NOT NULL
                  AND ticket_id != ''
                  AND (receipt_status IS NULL OR receipt_status = 'pending')
                ORDER BY id DESC
                LIMIT :limit
                """
            ),
            {"limit": batch},
        ).mappings().all()

        notification_tickets = [row["push_ticket_id"] for row in notification_rows]
        news_tickets = [row["ticket_id"] for row in news_rows]
        all_tickets = list(dict.fromkeys(notification_tickets + news_tickets))

        receipts = fetch_push_receipts(all_tickets)
        stats["notifications_checked"] = len(notification_rows)
        stats["news_checked"] = len(news_rows)

        for row in notification_rows:
            receipt = receipts.get(row["push_ticket_id"])
            if receipt is None:
                continue
            if receipt.status == "ok":
                db.execute(
                    text(
                        "UPDATE notifications SET push_receipt_status = 'ok' "
                        "WHERE id = :id"
                    ),
                    {"id": row["id"]},
                )
                stats["receipts_ok"] += 1
            elif receipt.status == "error":
                db.execute(
                    text(
                        "UPDATE notifications SET push_receipt_status = 'error' "
                        "WHERE id = :id"
                    ),
                    {"id": row["id"]},
                )
                stats["receipts_error"] += 1
                if receipt.error_code in DEAD_TOKEN_ERRORS:
                    stats["tokens_deactivated"] += _deactivate_by_ticket(
                        db, row["push_ticket_id"]
                    )
            else:
                stats["receipts_pending"] += 1

        for row in news_rows:
            receipt = receipts.get(row["ticket_id"])
            if receipt is None:
                continue
            if receipt.status == "ok":
                db.execute(
                    text(
                        "UPDATE news_push_logs SET receipt_status = 'ok' "
                        "WHERE id = :id"
                    ),
                    {"id": row["id"]},
                )
                stats["receipts_ok"] += 1
            elif receipt.status == "error":
                db.execute(
                    text(
                        "UPDATE news_push_logs SET receipt_status = 'error' "
                        "WHERE id = :id"
                    ),
                    {"id": row["id"]},
                )
                stats["receipts_error"] += 1
                if receipt.error_code in DEAD_TOKEN_ERRORS:
                    stats["tokens_deactivated"] += _deactivate_by_ticket(
                        db, row["ticket_id"]
                    )
            else:
                stats["receipts_pending"] += 1

        db.commit()
        stats["receipts_cleaned"] = cleanup_delivery_receipts(db)
    except Exception:
        db.rollback()
        logger.exception("Lỗi kiểm tra push receipt")
        raise
    finally:
        db.close()

    return stats


if __name__ == "__main__":
    print(check_push_receipts())
