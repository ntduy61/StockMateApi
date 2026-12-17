"""Trạng thái giao push có thể phục hồi (Phase 02E / Task 05–06).

Bối cảnh: Phase 02D commit ``notifications`` (``push_status='pending'``) **trước**
khi gọi Expo để tránh gửi trùng. Nhược điểm: nếu tiến trình bị kill sau commit
nhưng trước/sau push, bản ghi có thể kẹt ở ``pending`` hoặc ``processing`` và
không bao giờ được gửi lại.

Phase 02E bổ sung state machine tối thiểu, **tận dụng cột có sẵn** (không tạo
bảng trùng chức năng):

``pending`` → ``processing`` → ``sent``
                          ↘ ``failed`` → (retry có giới hạn) → ``processing`` …

- ``pending``: đã tạo thông báo, chưa gửi.
- ``processing``: một tiến trình đang gửi; ``push_next_retry_at`` đóng vai trò
  **lease**. Hết lease mà vẫn ``processing`` ⇒ coi như tiến trình chết, phục hồi.
- ``sent``: ít nhất một thiết bị nhận thành công.
- ``failed``: gửi thất bại; ``push_next_retry_at`` là thời điểm được thử lại.
  Khi hết ``PUSH_MAX_ATTEMPTS`` ⇒ giữ ``failed`` và **không** retry nữa.

Không tuyên bố exactly-once: Expo/mạng có thể làm mất response. Mục tiêu là
**at-most-once cho cảnh báo** (alert đã đánh dấu ``is_triggered``) và retry có
giới hạn cho push, chấp nhận khả năng trùng rất thấp khi response bị mất.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.core.config import get_settings

logger = logging.getLogger(__name__)

PENDING = "pending"
PROCESSING = "processing"
SENT = "sent"
FAILED = "failed"

#: Thiết bị tối đa gửi cho một user (khớp Phase 02D).
MAX_DEVICES_PER_USER = 10


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _settings():
    return get_settings()


def _max_attempts(value: int | None) -> int:
    return int(value if value is not None else _settings().PUSH_MAX_ATTEMPTS)


def _lease_deadline(minutes: int | None = None) -> datetime:
    lease = int(
        minutes
        if minutes is not None
        else _settings().PUSH_PROCESSING_LEASE_MINUTES
    )
    return utcnow_naive() + timedelta(minutes=lease)


def claim_notification(
    db,
    notification_id: int,
    *,
    max_attempts: int | None = None,
    lease_minutes: int | None = None,
) -> bool:
    """Giành quyền gửi một thông báo (nguyên tử). True nếu được phép gửi.

    Tăng ``push_attempts`` ngay tại thời điểm claim để số lần thử phản ánh cả
    trường hợp tiến trình chết giữa chừng (không retry vô hạn).
    """
    now = utcnow_naive()
    result = db.execute(
        text(
            """
            UPDATE notifications
            SET push_status = :processing,
                push_next_retry_at = :lease,
                push_attempts = push_attempts + 1
            WHERE id = :id
              AND push_attempts < :max_attempts
              AND (
                    push_status IN (:pending, :failed)
                    OR (
                        push_status = :processing
                        AND (
                            push_next_retry_at IS NULL
                            OR push_next_retry_at < :now
                        )
                    )
              )
            """
        ),
        {
            "processing": PROCESSING,
            "lease": _lease_deadline(lease_minutes),
            "id": int(notification_id),
            "max_attempts": _max_attempts(max_attempts),
            "pending": PENDING,
            "failed": FAILED,
            "now": now,
        },
    )
    if result.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    return True


def mark_sent(db, notification_id: int, ticket_ids: list[str] | None = None) -> None:
    """Đánh dấu gửi thành công. Lưu ticket **đầu tiên** để tra receipt."""
    ticket = next((str(item) for item in (ticket_ids or []) if item), None)
    db.execute(
        text(
            """
            UPDATE notifications
            SET push_status = :sent,
                push_sent_at = :now,
                push_next_retry_at = NULL,
                push_ticket_id = COALESCE(:ticket, push_ticket_id),
                push_receipt_status = CASE
                    WHEN :ticket IS NULL THEN push_receipt_status
                    ELSE 'pending'
                END
            WHERE id = :id
            """
        ),
        {
            "sent": SENT,
            "now": utcnow_naive(),
            "ticket": ticket,
            "id": int(notification_id),
        },
    )
    db.commit()



def mark_failed(
    db,
    notification_id: int,
    *,
    retryable: bool = True,
    error_code: str | None = None,
    max_attempts: int | None = None,
) -> dict:
    """Đánh dấu thất bại; lên lịch retry nếu còn lượt và lỗi có thể retry."""
    settings = _settings()
    row = db.execute(
        text("SELECT push_attempts FROM notifications WHERE id = :id"),
        {"id": int(notification_id)},
    ).mappings().first()
    attempts = int(row["push_attempts"]) if row and row["push_attempts"] else 0
    limit = _max_attempts(max_attempts)

    schedule = bool(retryable) and attempts < limit
    next_retry = None
    if schedule:
        backoff = max(1, settings.PUSH_RETRY_BACKOFF_MINUTES) * max(1, attempts)
        next_retry = utcnow_naive() + timedelta(minutes=backoff)

    db.execute(
        text(
            """
            UPDATE notifications
            SET push_status = :failed,
                push_next_retry_at = :next_retry
            WHERE id = :id
            """
        ),
        {
            "failed": FAILED,
            "next_retry": next_retry,
            "id": int(notification_id),
        },
    )
    db.commit()

    if error_code:
        logger.info(
            "Push thất bại notification=%s error=%s attempts=%s/%s retry=%s",
            notification_id,
            error_code,
            attempts,
            limit,
            bool(schedule),
        )
    return {
        "attempts": attempts,
        "max_attempts": limit,
        "retry_scheduled": schedule,
        "next_retry_at": next_retry,
    }


def recover_stale_deliveries(db, *, max_attempts: int | None = None) -> int:
    """Phục hồi bản ghi ``processing`` bị bỏ dở (process bị kill/timeout)."""
    now = utcnow_naive()
    result = db.execute(
        text(
            """
            UPDATE notifications
            SET push_status = :pending,
                push_next_retry_at = :now
            WHERE push_status = :processing
              AND push_next_retry_at IS NOT NULL
              AND push_next_retry_at < :now
              AND push_attempts < :max_attempts
            """
        ),
        {
            "pending": PENDING,
            "processing": PROCESSING,
            "now": now,
            "max_attempts": _max_attempts(max_attempts),
        },
    )
    db.commit()
    recovered = int(result.rowcount or 0)
    if recovered:
        logger.info("Phục hồi %s push delivery bị bỏ dở", recovered)
    return recovered


def fetch_due_deliveries(
    db, *, limit: int = 50, max_attempts: int | None = None
) -> list[dict]:
    """Các thông báo đang chờ/đã thất bại còn lượt retry và đã đến hạn."""
    rows = db.execute(
        text(
            """
            SELECT id, user_id, alert_id, symbol, notification_type,
                   title, message, push_attempts
            FROM notifications
            WHERE push_attempts < :max_attempts
              AND (
                    (
                        push_status = :pending
                        AND (
                            push_next_retry_at IS NULL
                            OR push_next_retry_at <= :now
                        )
                    )
                    OR (
                        push_status = :failed
                        AND push_next_retry_at IS NOT NULL
                        AND push_next_retry_at <= :now
                    )
              )
            ORDER BY id ASC
            LIMIT :limit
            """
        ),
        {
            "pending": PENDING,
            "failed": FAILED,
            "max_attempts": _max_attempts(max_attempts),
            "now": utcnow_naive(),
            "limit": max(1, int(limit)),
        },
    ).mappings().all()
    return [dict(row) for row in rows]


def active_device_tokens(db, user_id: int) -> list[str]:
    """Token đang hoạt động của một user (không log giá trị token)."""
    rows = db.execute(
        text(
            """
            SELECT expo_push_token
            FROM push_devices
            WHERE user_id = :user_id
              AND is_active = 1
              AND expo_push_token IS NOT NULL
              AND expo_push_token != ''
            LIMIT :limit
            """
        ),
        {"user_id": int(user_id), "limit": MAX_DEVICES_PER_USER},
    ).mappings().all()
    return [row["expo_push_token"] for row in rows if row["expo_push_token"]]


def deactivate_token(db, token: str) -> None:
    """Vô hiệu hoá token chết (DeviceNotRegistered/InvalidToken)."""
    db.execute(
        text(
            """
            UPDATE push_devices
            SET is_active = 0, updated_at = :now
            WHERE expo_push_token = :token
            """
        ),
        {"now": utcnow_naive(), "token": token},
    )


def cleanup_delivery_receipts(
    db, *, retention_days: int | None = None
) -> int:
    """Xoá ticket id cũ khỏi bảng notifications (giảm dữ liệu lưu trữ)."""
    days = int(
        retention_days
        if retention_days is not None
        else _settings().PUSH_RECEIPT_RETENTION_DAYS
    )
    if days <= 0:
        return 0
    cutoff = utcnow_naive() - timedelta(days=days)
    result = db.execute(
        text(
            """
            UPDATE notifications
            SET push_ticket_id = NULL
            WHERE push_status = :sent
              AND push_sent_at IS NOT NULL
              AND push_sent_at < :cutoff
              AND push_ticket_id IS NOT NULL
            """
        ),
        {"sent": SENT, "cutoff": cutoff},
    )
    db.commit()
    return int(result.rowcount or 0)


__all__ = [
    "FAILED",
    "MAX_DEVICES_PER_USER",
    "PENDING",
    "PROCESSING",
    "SENT",
    "active_device_tokens",
    "claim_notification",
    "cleanup_delivery_receipts",
    "deactivate_token",
    "fetch_due_deliveries",
    "mark_failed",
    "mark_sent",
    "recover_stale_deliveries",
    "utcnow_naive",
]
