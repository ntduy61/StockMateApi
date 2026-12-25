"""Giám sát thông báo & push — ADMIN04 / TASK 04 (offline SQLite in-memory).

Kiểm tra: phân quyền backend, thống kê + danh sách + chi tiết thông báo,
**không lộ push token**, rà soát chống gửi trùng, và broadcast cũ được siết
lại: dùng ``require_admin`` + audit bắt buộc cùng transaction (audit lỗi ⇒ 503,
không gửi push, không tạo thông báo).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from app.core.security import create_access_token, password_hash
from app.models.models import AdminAuditLog, User
from app.services.session_service import create_session

PWD = "UserSecret123!"
FAKE_TOKEN = "ExponentPushToken[secret-token-value-123456]"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _insert_user(factory, username: str, *, role: str = "user") -> int:
    db = factory()
    try:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=password_hash.hash(PWD),
            full_name=username,
            role=role,
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return int(user.id)
    finally:
        db.close()


def _token_for(factory, username: str) -> str:
    db = factory()
    try:
        user = db.scalar(select(User).where(User.username == username))
        assert user is not None
        session, _raw = create_session(
            db,
            user,
            device_name="Test Device",
            user_agent="pytest",
            ip_address="127.0.0.1",
        )
        return create_access_token(user, session_id=int(session.id))
    finally:
        db.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _insert_device(factory, user_id: int, token: str = FAKE_TOKEN) -> int:
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO push_devices (user_id, expo_push_token, platform, "
                "device_name, is_active, created_at, updated_at) VALUES "
                "(:user_id, :token, 'android', 'Test phone', 1, :now, :now)"
            ),
            {"user_id": user_id, "token": token, "now": _utcnow()},
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def _insert_setting(factory, user_id: int, *, system: int = 1) -> None:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO notification_settings (user_id, news_notification, "
                "price_notification, watchlist_notification, system_notification) "
                "VALUES (:user_id, 1, 1, 1, :system)"
            ),
            {"user_id": user_id, "system": system},
        )
        db.commit()
    finally:
        db.close()


def _insert_notification(
    factory,
    user_id: int,
    *,
    symbol: str | None = "FPT",
    notification_type: str = "PRICE",
    title: str = "FPT đã giảm tới giá mục tiêu",
    message: str = "FPT đã giảm tới giá mục tiêu 25.000 đồng (giá hiện tại 24.000 đồng)",
    push_status: str | None = "sent",
    push_attempts: int = 1,
    receipt: str | None = "ok",
    ticket: str | None = "ticket-abc",
    alert_id: int | None = 1,
    created_at: datetime | None = None,
    next_retry_at: datetime | None = None,
) -> int:
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO notifications (user_id, alert_id, symbol, "
                "notification_type, title, message, current_price, target_price, "
                "is_read, push_status, push_sent_at, push_attempts, "
                "push_next_retry_at, push_ticket_id, push_receipt_status, "
                "created_at) VALUES (:user_id, :alert_id, :symbol, :type, :title, "
                ":message, 24000, 25000, 0, :push_status, :sent_at, :attempts, "
                ":next_retry, :ticket, :receipt, :created_at)"
            ),
            {
                "user_id": user_id,
                "alert_id": alert_id,
                "symbol": symbol,
                "type": notification_type,
                "title": title,
                "message": message,
                "push_status": push_status,
                "sent_at": (
                    created_at or _utcnow()
                ) if push_status == "sent" else None,
                "attempts": push_attempts,
                "next_retry": next_retry_at,
                "ticket": ticket,
                "receipt": receipt,
                "created_at": created_at or _utcnow(),
            },
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def _audit_rows(factory) -> list[AdminAuditLog]:
    db = factory()
    try:
        return list(db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id)).all())
    finally:
        db.close()


NOTIFICATION_ENDPOINTS = [
    ("get", "/api/admin/notifications/summary", {}),
    ("get", "/api/admin/notifications", {}),
    ("get", "/api/admin/notifications/1", {}),
    ("post", "/api/admin/notifications/broadcast", {"json": {"title": "T", "message": "M"}}),
]


def test_admin_notification_endpoints_require_admin(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_notif_anon", role="admin")
    for method, path, kwargs in NOTIFICATION_ENDPOINTS:
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 401, f"{method.upper()} {path}"

    _insert_user(factory, "plain_notif_user", role="user")
    headers = _auth(_token_for(factory, "plain_notif_user"))
    for method, path, kwargs in NOTIFICATION_ENDPOINTS:
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 403, f"{method.upper()} {path}"
        assert "items" not in response.text


def _seed_notifications(factory) -> dict[str, int]:
    _insert_user(factory, "adm_notif", role="admin")
    alice = _insert_user(factory, "alice", role="user")
    bob = _insert_user(factory, "bob", role="user")
    _insert_device(factory, alice)
    _insert_setting(factory, alice, system=1)
    now = _utcnow()
    ids = {
        "alice": alice,
        "bob": bob,
        "sent": _insert_notification(
            factory, alice, created_at=now - timedelta(hours=3)
        ),
        "failed": _insert_notification(
            factory,
            bob,
            notification_type="WATCHLIST",
            symbol="MWG",
            title="MWG biến động mạnh",
            message="MWG tăng 3% trong phiên",
            push_status="failed",
            push_attempts=3,
            receipt=None,
            ticket=None,
            alert_id=None,
            created_at=now - timedelta(hours=1),
            next_retry_at=now + timedelta(minutes=10),
        ),
        "pending": _insert_notification(
            factory,
            bob,
            notification_type="SYSTEM",
            symbol=None,
            title="Bảo trì hệ thống",
            message="Hệ thống bảo trì lúc 23:00",
            push_status=None,
            push_attempts=0,
            receipt=None,
            ticket=None,
            alert_id=None,
            created_at=now - timedelta(minutes=30),
        ),
    }
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO news_push_logs (user_id, news_id, status, attempts) "
                "VALUES (:user_id, 1, 'sent', 1)"
            ),
            {"user_id": alice},
        )
        db.execute(
            text(
                "INSERT INTO price_alerts (id, user_id, symbol, target_price, "
                "direction, is_enabled, is_triggered, created_at, updated_at) "
                "VALUES (1, :user_id, 'FPT', 25000, 'DOWN', 1, 0, :now, :now)"
            ),
            {"user_id": alice, "now": now},
        )
        db.commit()
    finally:
        db.close()
    return ids


def test_admin_notifications_summary_without_push_tokens(api_client):
    client, factory = api_client
    _seed_notifications(factory)
    headers = _auth(_token_for(factory, "adm_notif"))

    summary = client.get("/api/admin/notifications/summary", headers=headers)
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["tokens_exposed"] is False
    assert body["total"] == 3
    assert body["max_attempts"] >= 1
    assert body["retry_scheduled"] == 1
    by_status = {row["value"]: row["count"] for row in body["by_push_status"]}
    assert by_status == {"sent": 1, "failed": 1, "none": 1}
    by_type = {row["value"]: row["count"] for row in body["by_type"]}
    assert by_type["PRICE"] == 1 and by_type["WATCHLIST"] == 1
    assert body["receipt_status"]["ok"] == 1
    assert body["devices"]["total"] == 1
    assert body["devices"]["active"] == 1
    assert body["devices"]["tokens_exposed"] is False
    assert body["devices"]["by_platform"] == [{"value": "android", "count": 1}]
    assert body["news_push_logs"]["total"] == 1
    assert body["news_push_logs"]["sent"] == 1
    assert body["dedupe"]["news_push_log_duplicate_groups"] == 0
    assert body["error_message_column_available"] is False
    assert FAKE_TOKEN not in summary.text


def test_admin_notifications_list_filters_and_detail_without_tokens(api_client):
    client, factory = api_client
    ids = _seed_notifications(factory)
    headers = _auth(_token_for(factory, "adm_notif"))

    listing = client.get("/api/admin/notifications", headers=headers)
    assert listing.status_code == 200, listing.text
    list_body = listing.json()
    assert list_body["total"] == 3
    assert list_body["tokens_exposed"] is False
    assert FAKE_TOKEN not in listing.text
    assert all("has_ticket" in item for item in list_body["items"])
    assert all("push_ticket_id" not in item for item in list_body["items"])

    by_user = client.get(
        f"/api/admin/notifications?user_id={ids['bob']}", headers=headers
    ).json()
    assert by_user["total"] == 2
    failed = client.get(
        "/api/admin/notifications?push_status=failed", headers=headers
    ).json()
    assert [row["id"] for row in failed["items"]] == [ids["failed"]]
    assert failed["items"][0]["push_attempts"] == 3
    assert failed["items"][0]["has_ticket"] is False
    by_type_filter = client.get(
        "/api/admin/notifications?notification_type=WATCHLIST", headers=headers
    ).json()
    assert [row["id"] for row in by_type_filter["items"]] == [ids["failed"]]
    by_symbol = client.get(
        "/api/admin/notifications?symbol=MWG", headers=headers
    ).json()
    assert [row["id"] for row in by_symbol["items"]] == [ids["failed"]]
    by_search = client.get(
        "/api/admin/notifications?search=alice", headers=headers
    ).json()
    assert [row["id"] for row in by_search["items"]] == [ids["sent"]]
    by_receipt = client.get(
        "/api/admin/notifications?receipt_status=unknown", headers=headers
    ).json()
    assert by_receipt["total"] == 2

    today = _utcnow().date()
    by_date = client.get(
        f"/api/admin/notifications?date_from={(today - timedelta(days=1)).isoformat()}"
        f"&date_to={today.isoformat()}",
        headers=headers,
    ).json()
    assert by_date["total"] == 3
    bad_range = client.get(
        "/api/admin/notifications?date_from=2026-12-10&date_to=2026-12-01",
        headers=headers,
    )
    assert bad_range.status_code == 422

    page1 = client.get(
        "/api/admin/notifications?page=1&page_size=2", headers=headers
    ).json()
    assert page1["total_pages"] == 2 and len(page1["items"]) == 2

    detail = client.get(f"/api/admin/notifications/{ids['sent']}", headers=headers)
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["id"] == ids["sent"]
    assert detail_body["user"]["username"] == "alice"
    assert detail_body["alert"]["id"] == 1
    assert detail_body["device_stats"]["active"] == 1
    assert detail_body["device_stats"]["tokens_exposed"] is False
    assert detail_body["error_message_available"] is False
    assert "ticket-abc" not in detail.text
    assert FAKE_TOKEN not in detail.text

    missing = client.get("/api/admin/notifications/999999", headers=headers)
    assert missing.status_code == 404

    # Không có endpoint ghi/xóa thông báo trong phase này.
    assert (
        client.delete(
            f"/api/admin/notifications/{ids['sent']}", headers=headers
        ).status_code
        == 405
    )


def test_admin_broadcast_uses_require_admin_and_audits(api_client, monkeypatch):
    from app.api.v1.endpoints import notifications as notifications_endpoint

    client, factory = api_client
    ids = _seed_notifications(factory)
    headers = _auth(_token_for(factory, "adm_notif"))

    push_calls: list[str] = []

    def _fake_push(*, token, title, message, data=None):
        push_calls.append(token)
        return True

    monkeypatch.setattr(notifications_endpoint, "send_expo_push", _fake_push)

    response = client.post(
        "/api/admin/notifications/broadcast",
        json={"title": "Thông báo hệ thống", "message": "Bảo trì lúc 23:00"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["total_users"] == 1
    assert len(push_calls) == 1
    assert FAKE_TOKEN not in response.text

    rows = _audit_rows(factory)
    assert len(rows) == 1
    assert rows[0].action == "notification.broadcast"
    assert rows[0].admin_username == "adm_notif"
    assert FAKE_TOKEN not in (rows[0].details or "")
    assert "Thông báo hệ thống" in (rows[0].details or "")

    db = factory()
    try:
        created = db.execute(
            text(
                "SELECT COUNT(*) FROM notifications "
                "WHERE user_id = :user_id AND notification_type = 'SYSTEM'"
            ),
            {"user_id": ids["alice"]},
        ).scalar()
        assert int(created or 0) == 1
    finally:
        db.close()


def test_admin_broadcast_rolls_back_when_audit_fails_and_never_sends_push(
    api_client, monkeypatch
):
    from app.api.v1.endpoints import notifications as notifications_endpoint
    from app.services.admin_audit import AuditLogError

    client, factory = api_client
    _seed_notifications(factory)
    headers = _auth(_token_for(factory, "adm_notif"))

    def _forbidden_push(*_args, **_kwargs):  # pragma: no cover
        raise AssertionError("Không được gửi push khi audit thất bại")

    def _boom(*_args, **_kwargs):
        raise AuditLogError("audit bắt buộc thất bại (test)")

    monkeypatch.setattr(notifications_endpoint, "send_expo_push", _forbidden_push)
    monkeypatch.setattr(notifications_endpoint, "record_admin_audit", _boom)

    response = client.post(
        "/api/admin/notifications/broadcast",
        json={"title": "Thông báo hệ thống", "message": "Bảo trì lúc 23:00"},
        headers=headers,
    )
    assert response.status_code == 503, response.text

    db = factory()
    try:
        count = int(
            db.execute(text("SELECT COUNT(*) FROM notifications")).scalar() or 0
        )
        assert count == 3  # chỉ còn dữ liệu seed, không có thông báo SYSTEM mới
    finally:
        db.close()
    assert _audit_rows(factory) == []
