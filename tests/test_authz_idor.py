"""Kiểm thử phân quyền / IDOR với 2 người dùng độc lập (Phase 02B — Task 09).

Mỗi test xác nhận user A KHÔNG đọc/sửa/xóa được dữ liệu của user B, và user_id
luôn lấy từ danh tính đã xác thực (không tin client).
"""

from __future__ import annotations

from sqlalchemy import text

from app.core.security import password_hash
from app.models.models import User

PWD = "Secret123!"


def _mk_user(session_factory, username):
    db = session_factory()
    try:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=password_hash.hash(PWD),
            full_name=username,
            role="user",
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


def _token(client, username):
    body = client.post(
        "/api/auth/login", data={"username": username, "password": PWD}
    ).json()
    return {"Authorization": f"Bearer {body['access_token']}"}


def _seed_stock(session_factory):
    db = session_factory()
    try:
        db.execute(
            text(
                "INSERT OR IGNORE INTO stocks (id, symbol, name, exchange) "
                "VALUES (1, 'AAA', 'AAA Corp', 'HOSE')"
            )
        )
        db.commit()
    finally:
        db.close()


def test_watchlist_isolation(api_client):
    client, sf = api_client
    _seed_stock(sf)
    a_id = _mk_user(sf, "wa")
    b_id = _mk_user(sf, "wb")

    db = sf()
    try:
        db.execute(
            text("INSERT INTO watchlists (user_id, stock_id, note) VALUES (:u, 1, 'b-item')"),
            {"u": b_id},
        )
        db.commit()
        b_item = db.execute(
            text("SELECT id FROM watchlists WHERE user_id = :u"), {"u": b_id}
        ).scalar()
    finally:
        db.close()

    a_auth = _token(client, "wa")

    # A chỉ thấy watchlist của mình (rỗng).
    listing = client.get("/api/watchlist", headers=a_auth).json()
    assert listing["total"] == 0

    # A không xóa được item của B.
    resp = client.delete(f"/api/watchlist/{b_item}", headers=a_auth)
    assert resp.status_code == 404

    # Item của B vẫn còn.
    db = sf()
    try:
        assert db.execute(
            text("SELECT COUNT(*) FROM watchlists WHERE user_id = :u"), {"u": b_id}
        ).scalar() == 1
    finally:
        db.close()


def test_price_alerts_isolation(api_client):
    client, sf = api_client
    _seed_stock(sf)
    _mk_user(sf, "pa")
    b_id = _mk_user(sf, "pb")

    db = sf()
    try:
        result = db.execute(
            text("INSERT INTO price_alerts (user_id, symbol, target_price) VALUES (:u, 'AAA', 100)"),
            {"u": b_id},
        )
        db.commit()
        b_alert = result.lastrowid
    finally:
        db.close()

    a_auth = _token(client, "pa")
    assert client.get("/api/price-alerts", headers=a_auth).json()["items"] == []

    assert client.put(
        f"/api/price-alerts/{b_alert}", headers=a_auth, json={"target_price": 1}
    ).status_code == 404
    assert client.delete(
        f"/api/price-alerts/{b_alert}", headers=a_auth
    ).status_code == 404


def test_notifications_isolation(api_client):
    client, sf = api_client
    _mk_user(sf, "na")
    b_id = _mk_user(sf, "nb")

    db = sf()
    try:
        result = db.execute(
            text(
                "INSERT INTO notifications (user_id, symbol, title, message, is_read) "
                "VALUES (:u, 'AAA', 't', 'm', 0)"
            ),
            {"u": b_id},
        )
        db.commit()
        b_notif = result.lastrowid
    finally:
        db.close()

    a_auth = _token(client, "na")
    body = client.get("/api/notifications", headers=a_auth).json()
    assert body["total"] == 0
    assert client.get("/api/notifications/unread-count", headers=a_auth).json() == {
        "unread_count": 0
    }
    assert client.patch(
        f"/api/notifications/{b_notif}/read", headers=a_auth
    ).status_code == 404


def test_portfolio_isolation(api_client):
    client, sf = api_client
    _mk_user(sf, "pfa")
    b_id = _mk_user(sf, "pfb")

    db = sf()
    try:
        result = db.execute(
            text("INSERT INTO investment_portfolios (user_id, name) VALUES (:u, 'B')"),
            {"u": b_id},
        )
        db.commit()
        b_portfolio = result.lastrowid
    finally:
        db.close()

    a_auth = _token(client, "pfa")

    # Danh sách portfolio của A rỗng.
    listing = client.get("/api/portfolio/", headers=a_auth).json()
    assert listing["data"] == []

    # Không xem summary / thêm giao dịch vào portfolio của B.
    assert client.get(
        f"/api/portfolio/{b_portfolio}/summary", headers=a_auth
    ).status_code == 404
    assert client.post(
        f"/api/portfolio/{b_portfolio}/transactions",
        headers=a_auth,
        json={"symbol": "AAA", "transaction_type": "BUY", "quantity": 100, "price": 10000},
    ).status_code == 404


def test_update_profile_does_not_touch_other_user(api_client):
    client, sf = api_client
    a_id = _mk_user(sf, "ua")
    b_id = _mk_user(sf, "ub")

    a_auth = _token(client, "ua")
    resp = client.patch(
        "/api/auth/me", headers=a_auth, json={"full_name": "Changed A"}
    )
    assert resp.status_code == 200

    db = sf()
    try:
        b_name = db.execute(
            text("SELECT full_name FROM users WHERE id = :u"), {"u": b_id}
        ).scalar()
        a_name = db.execute(
            text("SELECT full_name FROM users WHERE id = :u"), {"u": a_id}
        ).scalar()
    finally:
        db.close()

    assert a_name == "Changed A"
    assert b_name == "ub"
