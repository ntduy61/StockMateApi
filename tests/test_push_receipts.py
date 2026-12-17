"""Unit test kiểm tra Expo push receipt (Phase 02E / Task 06).

- Receipt `ok` ⇒ đánh dấu đã xác nhận.
- `DeviceNotRegistered` đến muộn ⇒ vô hiệu hoá **đúng thiết bị** qua
  `push_devices.last_ticket_id` (không lưu token ở bảng khác).
- Ticket chưa có receipt ⇒ giữ `pending` để kiểm tra lại, không gửi lại.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.scripts.check_push_receipts import check_push_receipts
from app.services.push_service import ReceiptResult, set_push_provider


class FakeReceiptProvider:
    def __init__(self, receipts: dict[str, ReceiptResult]) -> None:
        self.receipts = receipts
        self.calls: list[list[str]] = []

    def send(self, token, title, message, data=None):  # pragma: no cover
        raise AssertionError("Không gửi push trong test receipt")

    def get_receipts(self, ticket_ids):
        self.calls.append(list(ticket_ids))
        return {
            ticket: self.receipts.get(
                ticket, ReceiptResult(ticket_id=ticket, status="pending")
            )
            for ticket in ticket_ids
        }


@pytest.fixture()
def receipt_factory():
    provider = FakeReceiptProvider(
        {
            "ticket-ok": ReceiptResult(ticket_id="ticket-ok", status="ok"),
            "ticket-dead": ReceiptResult(
                ticket_id="ticket-dead",
                status="error",
                error_code="DeviceNotRegistered",
            ),
        }
    )
    set_push_provider(provider)
    try:
        yield provider
    finally:
        set_push_provider(None)


def _setup_rows(factory):
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO push_devices "
                "(id, user_id, expo_push_token, platform, is_active, last_ticket_id) "
                "VALUES (1, 1, 'ExponentPushToken[ok]', 'android', 1, 'ticket-ok'), "
                "(2, 1, 'ExponentPushToken[dead]', 'android', 1, 'ticket-dead')"
            )
        )
        db.execute(
            text(
                "INSERT INTO notifications "
                "(id, user_id, notification_type, title, message, push_status, "
                "push_attempts, push_ticket_id, push_receipt_status) "
                "VALUES (1, 1, 'PRICE', 'A', 'B', 'sent', 1, 'ticket-ok', 'pending'), "
                "(2, 1, 'PRICE', 'A', 'B', 'sent', 1, 'ticket-dead', 'pending')"
            )
        )
        db.commit()
    finally:
        db.close()


def test_receipt_ok_and_dead_token_deactivated(api_client, receipt_factory):
    _client, factory = api_client
    _setup_rows(factory)

    stats = check_push_receipts(session_factory=factory)

    assert stats["notifications_checked"] == 2
    assert stats["receipts_ok"] == 1
    assert stats["receipts_error"] == 1
    assert stats["tokens_deactivated"] == 1

    db = factory()
    try:
        rows = db.execute(
            text("SELECT id, push_receipt_status FROM notifications ORDER BY id")
        ).all()
        assert rows == [(1, "ok"), (2, "error")]

        active = dict(
            db.execute(
                text("SELECT id, is_active FROM push_devices ORDER BY id")
            ).all()
        )
        assert active == {1: 1, 2: 0}
    finally:
        db.close()


def test_receipt_missing_keeps_pending_and_is_not_resent(
    api_client, receipt_factory
):
    _client, factory = api_client
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO notifications "
                "(id, user_id, notification_type, title, message, push_status, "
                "push_attempts, push_ticket_id, push_receipt_status) "
                "VALUES (1, 1, 'PRICE', 'A', 'B', 'sent', 1, 'ticket-later', 'pending')"
            )
        )
        db.commit()
    finally:
        db.close()

    stats = check_push_receipts(session_factory=factory)

    assert stats["receipts_pending"] == 1
    assert stats["receipts_ok"] == 0
    assert stats["receipts_error"] == 0
    # Không gửi lại push — chỉ tra receipt.
    assert receipt_factory.calls == [["ticket-later"]]

    db = factory()
    try:
        status = db.execute(
            text("SELECT push_receipt_status FROM notifications WHERE id = 1")
        ).scalar()
        assert status == "pending"
    finally:
        db.close()


def test_receipt_batch_is_deduplicated(api_client, receipt_factory):
    _client, factory = api_client
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO notifications "
                "(id, user_id, notification_type, title, message, push_status, "
                "push_attempts, push_ticket_id, push_receipt_status) "
                "VALUES (1, 1, 'PRICE', 'A', 'B', 'sent', 1, 'ticket-ok', 'pending'), "
                "(2, 1, 'PRICE', 'A', 'B', 'sent', 1, 'ticket-ok', 'pending')"
            )
        )
        db.commit()
    finally:
        db.close()

    check_push_receipts(session_factory=factory)

    assert receipt_factory.calls == [["ticket-ok"]]
