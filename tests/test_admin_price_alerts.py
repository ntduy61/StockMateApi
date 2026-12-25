"""Giám sát cảnh báo giá — ADMIN04 / TASK 03 (offline SQLite in-memory).

Kiểm tra: phân quyền backend, thống kê đang bật/đã kích hoạt/đã gửi/thất bại,
tìm kiếm/lọc theo người dùng – mã – trạng thái, chi tiết + lịch sử gửi, và
**không có endpoint sửa mức giá mục tiêu** (chỉ đọc).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from app.core.security import create_access_token, password_hash
from app.models.models import User
from app.services.session_service import create_session

PWD = "UserSecret123!"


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


def _insert_stock(factory, symbol: str, current_price: float) -> int:
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO stocks (symbol, name, exchange, status, current_price, "
                "reference_price) VALUES (:symbol, :name, 'HOSE', 'active', :price, :price)"
            ),
            {"symbol": symbol, "name": f"Công ty {symbol}", "price": current_price},
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def _insert_price(factory, stock_id: int, trading_date, close_price: float) -> None:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO stock_prices (stock_id, trading_date, open_price, "
                "high_price, low_price, close_price, adjusted_close, volume, "
                "value_traded) VALUES (:stock_id, :trading_date, :close, :close, "
                ":close, :close, :close, 1000, 1000000)"
            ),
            {
                "stock_id": stock_id,
                "trading_date": trading_date.isoformat(),
                "close": close_price,
            },
        )
        db.commit()
    finally:
        db.close()


def _insert_alert(
    factory,
    user_id: int,
    symbol: str,
    *,
    target_price: float = 25000.0,
    direction: str = "DOWN",
    is_enabled: int = 1,
    is_triggered: int = 0,
    triggered_at: datetime | None = None,
    last_checked_price: float | None = None,
) -> int:
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO price_alerts (user_id, symbol, target_price, direction, "
                "is_enabled, is_triggered, last_checked_price, triggered_at, "
                "created_at, updated_at) VALUES (:user_id, :symbol, :target_price, "
                ":direction, :is_enabled, :is_triggered, :last_checked, :triggered_at, "
                ":now, :now)"
            ),
            {
                "user_id": user_id,
                "symbol": symbol,
                "target_price": target_price,
                "direction": direction,
                "is_enabled": is_enabled,
                "is_triggered": is_triggered,
                "last_checked": last_checked_price,
                "triggered_at": triggered_at,
                "now": _utcnow(),
            },
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def _insert_notification(
    factory,
    user_id: int,
    alert_id: int,
    symbol: str,
    *,
    push_status: str | None = "sent",
    push_attempts: int = 1,
    receipt: str | None = "ok",
    created_at: datetime | None = None,
    sent_at: datetime | None = None,
) -> int:
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO notifications (user_id, alert_id, symbol, "
                "notification_type, title, message, current_price, target_price, "
                "is_read, push_status, push_sent_at, push_attempts, "
                "push_receipt_status, created_at) VALUES (:user_id, :alert_id, "
                ":symbol, 'PRICE', :title, :message, 24000, 25000, 0, :push_status, "
                ":sent_at, :attempts, :receipt, :created_at)"
            ),
            {
                "user_id": user_id,
                "alert_id": alert_id,
                "symbol": symbol,
                "title": f"{symbol} đã giảm tới giá mục tiêu",
                "message": f"{symbol} đã giảm tới giá mục tiêu 25.000 đồng",
                "push_status": push_status,
                "sent_at": sent_at or created_at or _utcnow(),
                "attempts": push_attempts,
                "receipt": receipt,
                "created_at": created_at or _utcnow(),
            },
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


ALERT_ENDPOINTS = [
    ("get", "/api/admin/price-alerts/summary", {}),
    ("get", "/api/admin/price-alerts", {}),
    ("get", "/api/admin/price-alerts/1", {}),
]


def test_admin_price_alert_endpoints_require_admin(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_alerts_anon", role="admin")
    for method, path, kwargs in ALERT_ENDPOINTS:
        assert getattr(client, method)(path, **kwargs).status_code == 401

    _insert_user(factory, "plain_alerts_user", role="user")
    headers = _auth(_token_for(factory, "plain_alerts_user"))
    for method, path, kwargs in ALERT_ENDPOINTS:
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 403, f"{method.upper()} {path}"


def _seed_alerts(factory) -> dict[str, int]:
    _insert_user(factory, "adm_alerts", role="admin")
    alice = _insert_user(factory, "alice", role="user")
    bob = _insert_user(factory, "bob", role="user")
    stock = _insert_stock(factory, "FPT", 24500.0)
    _insert_price(factory, stock, _utcnow().date() - timedelta(days=1), 24.0)
    now = _utcnow()
    a1 = _insert_alert(factory, alice, "FPT", target_price=25000.0, direction="DOWN")
    a2 = _insert_alert(
        factory, alice, "MWG", target_price=30000.0, direction="UP", is_enabled=0
    )
    a3 = _insert_alert(
        factory,
        bob,
        "FPT",
        target_price=20000.0,
        direction="DOWN",
        is_triggered=1,
        triggered_at=now - timedelta(hours=2),
    )
    _insert_notification(
        factory,
        alice,
        a1,
        "FPT",
        push_status="sent",
        receipt="ok",
        created_at=now - timedelta(hours=3),
    )
    _insert_notification(
        factory,
        alice,
        a1,
        "FPT",
        push_status="failed",
        receipt=None,
        push_attempts=2,
        created_at=now - timedelta(hours=1),
    )
    _insert_notification(
        factory,
        bob,
        a3,
        "FPT",
        push_status="sent",
        receipt="pending",
        created_at=now - timedelta(hours=2),
    )
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO watchlist_price_alert_logs (user_id, stock_id, symbol, "
                "trading_date, reference_price, current_price, change_percent, "
                "direction, threshold_level, notification_id, created_at) "
                "VALUES (:user_id, :stock_id, 'FPT', :trading_date, 24.0, 24.5, "
                "2.0833, 'UP', 2.0, NULL, :now)"
            ),
            {
                "user_id": bob,
                "stock_id": stock,
                "trading_date": (now - timedelta(days=1)).date().isoformat(),
                "now": now,
            },
        )
        db.commit()
    finally:
        db.close()
    return {"alice": alice, "bob": bob, "a1": a1, "a2": a2, "a3": a3}


def test_admin_price_alerts_summary_counts_states_and_push_history(api_client):
    client, factory = api_client
    _seed_alerts(factory)
    headers = _auth(_token_for(factory, "adm_alerts"))

    response = client.get("/api/admin/price-alerts/summary", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 3
    assert body["enabled"] == 2
    assert body["disabled"] == 1
    assert body["triggered"] == 1
    assert body["triggered_and_enabled"] == 1
    assert body["enabled_not_triggered"] == 1
    assert body["users_with_alerts"] == 2
    assert body["symbols_with_alerts"] == 2
    assert body["watchlist_alert_logs"] == 1
    notifications = body["notifications"]
    assert notifications["total"] == 3
    assert notifications["linked_to_alert"] == 3
    assert notifications["sent"] == 2
    assert notifications["failed"] == 1
    assert notifications["receipt_ok"] == 1
    assert notifications["receipt_pending"] == 1
    assert {row["value"]: row["count"] for row in body["by_direction"]} == {
        "DOWN": 2,
        "UP": 1,
    }
    assert body["read_only"] is True
    assert body["target_price_immutable"] is True


def test_admin_price_alerts_list_filters_search_and_paging(api_client):
    client, factory = api_client
    ids = _seed_alerts(factory)
    headers = _auth(_token_for(factory, "adm_alerts"))

    listing = client.get("/api/admin/price-alerts", headers=headers)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["total"] == 3
    assert body["read_only"] is True
    assert body["target_price_immutable"] is True
    by_id = {row["id"]: row for row in body["items"]}
    assert by_id[ids["a1"]]["username"] == "alice"
    assert by_id[ids["a1"]]["notifications_count"] == 2
    assert by_id[ids["a1"]]["last_push_status"] == "failed"
    assert by_id[ids["a1"]]["last_notified_at"] is not None
    assert by_id[ids["a3"]]["is_triggered"] is True
    assert by_id[ids["a3"]]["triggered_at"] is not None
    assert by_id[ids["a1"]]["target_price"] == 25000.0

    by_symbol = client.get("/api/admin/price-alerts?symbol=FPT", headers=headers).json()
    assert by_symbol["total"] == 2
    disabled = client.get(
        "/api/admin/price-alerts?status=disabled", headers=headers
    ).json()
    assert [row["id"] for row in disabled["items"]] == [ids["a2"]]
    triggered = client.get(
        "/api/admin/price-alerts?status=triggered", headers=headers
    ).json()
    assert [row["id"] for row in triggered["items"]] == [ids["a3"]]
    by_user = client.get(
        f"/api/admin/price-alerts?user_id={ids['bob']}", headers=headers
    ).json()
    assert [row["id"] for row in by_user["items"]] == [ids["a3"]]
    by_search = client.get(
        "/api/admin/price-alerts?search=alice", headers=headers
    ).json()
    assert by_search["total"] == 2

    page1 = client.get(
        "/api/admin/price-alerts?page=1&page_size=1", headers=headers
    ).json()
    assert page1["total_pages"] == 3 and len(page1["items"]) == 1

    bad = client.get("/api/admin/price-alerts?status=unknown", headers=headers)
    assert bad.status_code == 422


def test_admin_price_alert_detail_and_no_write_endpoints(api_client):
    client, factory = api_client
    ids = _seed_alerts(factory)
    headers = _auth(_token_for(factory, "adm_alerts"))

    detail = client.get(f"/api/admin/price-alerts/{ids['a3']}", headers=headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["alert"]["id"] == ids["a3"]
    assert body["alert"]["username"] == "bob"
    assert body["notifications_total"] == 1
    assert body["notifications"][0]["push_status"] == "sent"
    assert body["notifications"][0]["push_receipt_status"] == "pending"
    assert body["watchlist_alert_logs"][0]["symbol"] == "FPT"
    context = body["price_context"]
    assert context["name"] == "Công ty FPT"
    assert context["current_price"] == 24500.0
    assert context["latest_close_price"] == 24.0
    assert context["price_unit"] == "vnd"
    assert body["read_only"] is True
    assert body["target_price_immutable"] is True

    missing = client.get("/api/admin/price-alerts/999999", headers=headers)
    assert missing.status_code == 404

    # Không có endpoint ghi: không thể sửa mức giá mục tiêu của người dùng.
    patch = client.patch(
        f"/api/admin/price-alerts/{ids['a1']}",
        json={"target_price": 1.0},
        headers=headers,
    )
    assert patch.status_code == 405
    delete = client.delete(f"/api/admin/price-alerts/{ids['a1']}", headers=headers)
    assert delete.status_code == 405
    post = client.post(
        "/api/admin/price-alerts", json={"symbol": "FPT"}, headers=headers
    )
    assert post.status_code == 405

    db = factory()
    try:
        target = db.execute(
            text("SELECT target_price FROM price_alerts WHERE id = :id"),
            {"id": ids["a1"]},
        ).scalar()
        assert float(target) == 25000.0
    finally:
        db.close()
