"""Unit test state machine giao push (Phase 02E / Task 05) trên SQLite.

Kiểm tra các tình huống mà Phase 02D chưa xử lý:
- Process chết sau commit, trước push ⇒ bản ghi `processing` hết lease được phục hồi.
- Retry có giới hạn `PUSH_MAX_ATTEMPTS`, không gửi lại vô hạn.
- Hai tiến trình không cùng gửi một notification (claim nguyên tử).
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import text

from app.services.push_delivery import (
    FAILED,
    PENDING,
    PROCESSING,
    SENT,
    claim_notification,
    cleanup_delivery_receipts,
    fetch_due_deliveries,
    mark_failed,
    mark_sent,
    recover_stale_deliveries,
    utcnow_naive,
)


def _insert_notification(db, *, push_status=PENDING, attempts=0, next_retry=None):
    return db.execute(
        text(
            """
            INSERT INTO notifications
                (user_id, notification_type, title, message, push_status,
                 push_attempts, push_next_retry_at)
            VALUES (1, 'PRICE', 'Cảnh báo AAA', 'nội dung', :status, :attempts,
                    :next_retry)
            """
        ),
        {
            "status": push_status,
            "attempts": attempts,
            "next_retry": next_retry,
        },
    ).lastrowid


def test_claim_is_exclusive_until_lease_expires(api_client):
    _client, factory = api_client
    db = factory()
    try:
        notification_id = _insert_notification(db)
        db.commit()

        assert claim_notification(db, notification_id) is True
        # Tiến trình thứ hai không được claim khi lease còn hiệu lực.
        assert claim_notification(db, notification_id) is False

        row = db.execute(
            text(
                "SELECT push_status, push_attempts FROM notifications "
                "WHERE id = :id"
            ),
            {"id": notification_id},
        ).mappings().one()
        assert row["push_status"] == PROCESSING
        assert row["push_attempts"] == 1
    finally:
        db.close()


def test_recover_stale_processing_and_retry(api_client):
    _client, factory = api_client
    db = factory()
    try:
        expired = utcnow_naive() - timedelta(minutes=30)
        notification_id = _insert_notification(
            db, push_status=PROCESSING, attempts=1, next_retry=expired
        )
        db.commit()

        recovered = recover_stale_deliveries(db)
        assert recovered == 1

        row = db.execute(
            text("SELECT push_status FROM notifications WHERE id = :id"),
            {"id": notification_id},
        ).scalar()
        assert row == PENDING

        due = fetch_due_deliveries(db, limit=10)
        assert [item["id"] for item in due] == [notification_id]
        assert claim_notification(db, notification_id) is True
    finally:
        db.close()


def test_mark_sent_stores_ticket_and_clears_retry(api_client):
    _client, factory = api_client
    db = factory()
    try:
        notification_id = _insert_notification(db)
        db.commit()
        assert claim_notification(db, notification_id) is True

        mark_sent(db, notification_id, ["ticket-1"])

        row = db.execute(
            text(
                "SELECT push_status, push_ticket_id, push_receipt_status, "
                "push_next_retry_at, push_sent_at FROM notifications WHERE id = :id"
            ),
            {"id": notification_id},
        ).mappings().one()
        assert row["push_status"] == SENT
        assert row["push_ticket_id"] == "ticket-1"
        assert row["push_receipt_status"] == "pending"
        assert row["push_next_retry_at"] is None
        assert row["push_sent_at"] is not None
    finally:
        db.close()


def test_mark_failed_respects_max_attempts(api_client):
    _client, factory = api_client
    db = factory()
    try:
        notification_id = _insert_notification(db, attempts=3)
        db.commit()

        outcome = mark_failed(db, notification_id, retryable=True)

        assert outcome["attempts"] == 3
        assert outcome["max_attempts"] == 3
        assert outcome["retry_scheduled"] is False
        assert outcome["next_retry_at"] is None

        row = db.execute(
            text("SELECT push_status FROM notifications WHERE id = :id"),
            {"id": notification_id},
        ).scalar()
        assert row == FAILED
        # Hết lượt ⇒ không còn trong danh sách retry.
        assert fetch_due_deliveries(db, limit=10) == []
    finally:
        db.close()


def test_failed_with_remaining_attempt_is_rescheduled(api_client):
    _client, factory = api_client
    db = factory()
    try:
        notification_id = _insert_notification(db, attempts=1)
        db.commit()

        outcome = mark_failed(db, notification_id, retryable=True)
        assert outcome["retry_scheduled"] is True
        assert outcome["next_retry_at"] is not None

        # Chưa đến hạn ⇒ chưa retry.
        assert fetch_due_deliveries(db, limit=10) == []

        db.execute(
            text(
                "UPDATE notifications SET push_next_retry_at = :past WHERE id = :id"
            ),
            {"past": utcnow_naive() - timedelta(minutes=1), "id": notification_id},
        )
        db.commit()
        assert [item["id"] for item in fetch_due_deliveries(db, limit=10)] == [
            notification_id
        ]
    finally:
        db.close()


def test_non_retryable_failure_does_not_schedule(api_client):
    _client, factory = api_client
    db = factory()
    try:
        notification_id = _insert_notification(db, attempts=1)
        db.commit()

        outcome = mark_failed(db, notification_id, retryable=False)
        assert outcome["retry_scheduled"] is False
        assert fetch_due_deliveries(db, limit=10) == []
    finally:
        db.close()


def test_cleanup_delivery_receipts_removes_old_ticket(api_client):
    _client, factory = api_client
    db = factory()
    try:
        notification_id = _insert_notification(db, push_status=SENT, attempts=1)
        db.execute(
            text(
                "UPDATE notifications SET push_ticket_id = 'old-ticket', "
                "push_sent_at = :old WHERE id = :id"
            ),
            {
                "old": utcnow_naive() - timedelta(days=60),
                "id": notification_id,
            },
        )
        db.commit()

        cleaned = cleanup_delivery_receipts(db, retention_days=14)
        assert cleaned == 1

        value = db.execute(
            text("SELECT push_ticket_id FROM notifications WHERE id = :id"),
            {"id": notification_id},
        ).scalar()
        assert value is None
    finally:
        db.close()
