"""Integration test Expo receipt trên MariaDB (Phase 02E / Task 06).

Xác nhận trên DB thật: receipt `DeviceNotRegistered` đến muộn ⇒ vô hiệu hoá đúng
thiết bị qua `push_devices.last_ticket_id`, không log token.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.scripts.check_push_receipts import check_push_receipts
from app.services.push_service import ReceiptResult, set_push_provider

pytestmark = pytest.mark.mariadb


class FakeReceiptProvider:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def send(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("Không gửi push trong test receipt")

    def get_receipts(self, ticket_ids):
        self.calls.append(list(ticket_ids))
        return {
            ticket: self.mapping.get(
                ticket, ReceiptResult(ticket_id=ticket, status="pending")
            )
            for ticket in ticket_ids
        }


@pytest.fixture()
def receipt_provider():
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


def test_receipt_ok_and_dead_token_deactivated_mariadb(
    clean_db, maria_engine, maria_session_factory, receipt_provider
):
    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (id, username, email, password_hash, is_active) "
            "VALUES (1, 'receipt_user', 'receipt@example.com', 'x', 1)"
        )
        conn.exec_driver_sql(
            "INSERT INTO push_devices "
            "(id, user_id, expo_push_token, platform, is_active, last_ticket_id) "
            "VALUES (1, 1, 'ExponentPushToken[ok]', 'android', 1, 'ticket-ok'), "
            "(2, 1, 'ExponentPushToken[dead]', 'android', 1, 'ticket-dead')"
        )
        conn.exec_driver_sql(
            "INSERT INTO notifications "
            "(id, user_id, notification_type, title, message, push_status, "
            "push_attempts, push_ticket_id, push_receipt_status) "
            "VALUES (1, 1, 'PRICE', 'A', 'B', 'sent', 1, 'ticket-ok', 'pending'), "
            "(2, 1, 'PRICE', 'A', 'B', 'sent', 1, 'ticket-dead', 'pending')"
        )

    stats = check_push_receipts(session_factory=maria_session_factory)

    assert stats["notifications_checked"] == 2
    assert stats["receipts_ok"] == 1
    assert stats["receipts_error"] == 1
    assert stats["tokens_deactivated"] == 1

    with maria_engine.connect() as conn:
        statuses = dict(
            conn.execute(
                text("SELECT id, push_receipt_status FROM notifications")
            ).all()
        )
        active = dict(
            conn.execute(text("SELECT id, is_active FROM push_devices")).all()
        )
    assert statuses == {1: "ok", 2: "error"}
    assert active == {1: 1, 2: 0}
