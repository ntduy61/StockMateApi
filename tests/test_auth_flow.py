"""Integration test luồng xác thực (Phase 02B) — chạy offline trên SQLite.

Bao phủ: register, login (thành công/thất bại/rate limit), refresh rotation,
reuse detection, logout, logout-all, change-password, update profile,
delete account.
"""

from __future__ import annotations

from sqlalchemy import text

from app.core.security import decode_access_token, password_hash
from app.models.models import User

PWD = "Secret123!"


def _create_user(session_factory, username, password=PWD, role="user"):
    db = session_factory()
    try:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=password_hash.hash(password),
            full_name=f"{username.title()} Name",
            role=role,
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


def _login(client, username, password=PWD):
    return client.post(
        "/api/auth/login",
        data={"username": username, "password": password},
    )


def _auth(access_token):
    return {"Authorization": f"Bearer {access_token}"}


def test_register_creates_user_and_notification_settings(api_client):
    client, session_factory = api_client

    response = client.post(
        "/api/auth/register",
        json={
            "username": "newuser",
            "email": "newuser@example.com",
            "password": PWD,
            "full_name": "New User",
        },
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["username"] == "newuser"
    assert body["role"] == "user"

    db = session_factory()
    try:
        count = db.execute(
            text("SELECT COUNT(*) FROM notification_settings WHERE user_id = :uid"),
            {"uid": body["id"]},
        ).scalar()
        assert count == 1
    finally:
        db.close()


def test_register_duplicate_returns_409(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "dupuser")

    response = client.post(
        "/api/auth/register",
        json={
            "username": "dupuser",
            "email": "someone@example.com",
            "password": PWD,
            "full_name": "Dup",
        },
    )
    assert response.status_code == 409


def test_login_success_returns_access_and_refresh(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "alice")

    response = _login(client, "alice")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["token_type"] == "bearer"
    assert body["access_token"]
    assert body["refresh_token"]
    assert body["expires_in"] == 30 * 60

    payload = decode_access_token(body["access_token"])
    assert payload["typ"] == "access"
    assert payload["sid"]


def test_login_wrong_password_returns_401_generic(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "bob")

    response = _login(client, "bob", password="wrong-password")
    assert response.status_code == 401
    assert response.json()["detail"] == "Sai tài khoản hoặc mật khẩu"


def test_login_rate_limit_returns_429_with_retry_after(api_client):
    client, _ = api_client

    # 5 lần sai còn được xử lý, lần thứ 6 bị chặn.
    for _ in range(5):
        response = _login(client, "ghost", password="bad-password")
        assert response.status_code == 401

    blocked = _login(client, "ghost", password="bad-password")
    assert blocked.status_code == 429
    assert "retry-after" in {k.lower() for k in blocked.headers.keys()}
    # Không tiết lộ tài khoản có tồn tại hay không.
    assert "ghost" not in blocked.text


def test_login_rate_limit_is_per_identity(api_client):
    client, _ = api_client

    for _ in range(6):
        _login(client, "lockme", password="bad")

    # Tài khoản khác không bị ảnh hưởng bởi việc brute-force "lockme".
    other = _login(client, "another", password="bad")
    assert other.status_code == 401


def _tokens(client, username):
    body = _login(client, username).json()
    return body["access_token"], body["refresh_token"]


def test_refresh_rotation_and_reuse_detection(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "carol")

    access1, refresh1 = _tokens(client, "carol")

    rotated = client.post("/api/auth/refresh", json={"refresh_token": refresh1})
    assert rotated.status_code == 200, rotated.text
    body = rotated.json()
    access2, refresh2 = body["access_token"], body["refresh_token"]
    assert refresh2 != refresh1
    # Access token mới vẫn hợp lệ và cùng phiên (sid).
    payload2 = decode_access_token(access2)
    assert payload2["typ"] == "access"
    assert payload2["sid"] == decode_access_token(access1)["sid"]
    assert body["expires_in"] == 30 * 60

    # Access token cũ vẫn dùng được khi session còn sống.
    assert client.get("/api/auth/me", headers=_auth(access1)).status_code == 200

    # Tái sử dụng refresh token cũ ⇒ phát hiện reuse ⇒ thu hồi phiên.
    reuse = client.post("/api/auth/refresh", json={"refresh_token": refresh1})
    assert reuse.status_code == 401

    # Phiên đã bị thu hồi ⇒ access token cũ và refresh mới đều bị từ chối.
    assert client.get("/api/auth/me", headers=_auth(access1)).status_code == 401
    assert client.post(
        "/api/auth/refresh", json={"refresh_token": refresh2}
    ).status_code == 401


def test_refresh_rejects_access_token_as_refresh(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "dave")
    access, _ = _tokens(client, "dave")

    # Dùng access token (JWT) làm refresh token ⇒ phải bị từ chối.
    response = client.post("/api/auth/refresh", json={"refresh_token": access})
    assert response.status_code == 401


def test_logout_revokes_current_session_only_and_is_idempotent(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "erin")

    access_a, _ = _tokens(client, "erin")
    access_b, _ = _tokens(client, "erin")

    first = client.post("/api/auth/logout", headers=_auth(access_a), json={})
    assert first.status_code == 200
    assert first.json()["revoked"] is True

    # Session A bị thu hồi.
    assert client.get("/api/auth/me", headers=_auth(access_a)).status_code == 401
    # Session B không bị ảnh hưởng.
    assert client.get("/api/auth/me", headers=_auth(access_b)).status_code == 200

    # Idempotent: logout lần 2 vẫn 200.
    second = client.post("/api/auth/logout", headers=_auth(access_a), json={})
    assert second.status_code == 200


def test_logout_all_revokes_every_session(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "frank")

    access_a, _ = _tokens(client, "frank")
    access_b, _ = _tokens(client, "frank")

    response = client.post("/api/auth/logout-all", headers=_auth(access_a))
    assert response.status_code == 200
    assert response.json()["revoked_sessions"] >= 2

    assert client.get("/api/auth/me", headers=_auth(access_a)).status_code == 401
    assert client.get("/api/auth/me", headers=_auth(access_b)).status_code == 401


def test_change_password_policy(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "grace")

    access_a, _ = _tokens(client, "grace")
    access_b, _ = _tokens(client, "grace")

    wrong = client.post(
        "/api/auth/change-password",
        headers=_auth(access_a),
        json={"current_password": "nope", "new_password": "NewSecret123!"},
    )
    assert wrong.status_code == 400

    ok = client.post(
        "/api/auth/change-password",
        headers=_auth(access_a),
        json={"current_password": PWD, "new_password": "NewSecret123!"},
    )
    assert ok.status_code == 200, ok.text

    # Mật khẩu cũ không còn đăng nhập được; mật khẩu mới thì được.
    assert _login(client, "grace", password=PWD).status_code == 401
    assert _login(client, "grace", password="NewSecret123!").status_code == 200

    # Phiên khác bị thu hồi, phiên hiện tại giữ nguyên.
    assert client.get("/api/auth/me", headers=_auth(access_b)).status_code == 401
    assert client.get("/api/auth/me", headers=_auth(access_a)).status_code == 200


def test_update_profile_only_changes_full_name(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "heidi")
    access, _ = _tokens(client, "heidi")

    response = client.patch(
        "/api/auth/me",
        headers=_auth(access),
        json={"full_name": "  Heidi Updated  ", "role": "admin", "is_active": False},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["full_name"] == "Heidi Updated"
    assert body["role"] == "user"          # không bị nâng quyền
    assert body["is_active"] is True       # không bị tắt


def test_update_profile_rejects_empty_full_name(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "ivan")
    access, _ = _tokens(client, "ivan")

    response = client.patch(
        "/api/auth/me", headers=_auth(access), json={"full_name": ""}
    )
    assert response.status_code == 422



def _seed_personal_data(session_factory, user_id: int) -> int:
    """Chèn dữ liệu cá nhân vào mọi bảng; trả về portfolio_id."""
    db = session_factory()
    try:
        db.execute(
            text(
                "INSERT INTO notification_settings (user_id) VALUES (:u)"
            ),
            {"u": user_id},
        )
        db.execute(
            text(
                "INSERT INTO notifications (user_id, symbol, title, message) "
                "VALUES (:u, 'AAA', 't', 'm')"
            ),
            {"u": user_id},
        )
        db.execute(
            text(
                "INSERT INTO price_alerts (user_id, symbol, target_price) "
                "VALUES (:u, 'AAA', 10000)"
            ),
            {"u": user_id},
        )
        db.execute(
            text(
                "INSERT INTO push_devices (user_id, expo_push_token, is_active) "
                "VALUES (:u, :tok, 1)"
            ),
            {"u": user_id, "tok": f"ExponentPushToken[user{user_id}]"},
        )
        db.execute(
            text("INSERT INTO news_push_logs (user_id, news_id) VALUES (:u, 1)"),
            {"u": user_id},
        )
        db.execute(
            text(
                "INSERT INTO watchlist_price_alert_logs (user_id, stock_id, symbol) "
                "VALUES (:u, 1, 'AAA')"
            ),
            {"u": user_id},
        )
        db.execute(
            text("INSERT INTO watchlists (user_id, stock_id) VALUES (:u, 1)"),
            {"u": user_id},
        )
        result = db.execute(
            text("INSERT INTO investment_portfolios (user_id, name) VALUES (:u, 'P')"),
            {"u": user_id},
        )
        portfolio_id = result.lastrowid
        db.execute(
            text(
                "INSERT INTO investment_transactions "
                "(portfolio_id, symbol, transaction_type, quantity, price) "
                "VALUES (:p, 'AAA', 'BUY', 100, 10000)"
            ),
            {"p": portfolio_id},
        )
        db.execute(
            text(
                "INSERT INTO investment_fee_settings (portfolio_id) VALUES (:p)"
            ),
            {"p": portfolio_id},
        )
        db.commit()
        return int(portfolio_id)
    finally:
        db.close()


def _count_personal_rows(session_factory, user_id: int) -> dict[str, int]:
    tables = [
        "notification_settings",
        "notifications",
        "price_alerts",
        "push_devices",
        "news_push_logs",
        "watchlist_price_alert_logs",
        "watchlists",
        "investment_portfolios",
        "user_sessions",
    ]
    db = session_factory()
    try:
        return {
            name: db.execute(
                text(f"SELECT COUNT(*) FROM {name} WHERE user_id = :u"),
                {"u": user_id},
            ).scalar()
            for name in tables
        }
    finally:
        db.close()


def test_delete_account_requires_correct_password(api_client):
    client, session_factory = api_client
    user_id = _create_user(session_factory, "judy")
    access, _ = _tokens(client, "judy")

    response = client.request(
        "DELETE",
        "/api/auth/me",
        headers=_auth(access),
        json={"password": "wrong-password"},
    )
    assert response.status_code == 400
    # Tài khoản vẫn còn.
    assert _login(client, "judy").status_code == 200


def test_delete_account_removes_only_own_data(api_client):
    client, session_factory = api_client
    victim_id = _create_user(session_factory, "victim")
    other_id = _create_user(session_factory, "other")

    _seed_personal_data(session_factory, victim_id)
    _seed_personal_data(session_factory, other_id)

    access, _ = _tokens(client, "victim")

    response = client.request(
        "DELETE",
        "/api/auth/me",
        headers=_auth(access),
        json={"password": PWD},
    )
    assert response.status_code == 200, response.text
    deleted = response.json()["deleted"]
    assert deleted["users"] == 1

    # Toàn bộ dữ liệu cá nhân của victim = 0.
    victim_counts = _count_personal_rows(session_factory, victim_id)
    assert all(value == 0 for value in victim_counts.values()), victim_counts

    # Không thể đăng nhập lại.
    assert _login(client, "victim").status_code == 401
    # Token cũ bị từ chối.
    assert client.get("/api/auth/me", headers=_auth(access)).status_code == 401

    # Dữ liệu của user khác còn nguyên và vẫn đăng nhập được.
    other_counts = _count_personal_rows(session_factory, other_id)
    assert other_counts["watchlists"] == 1
    assert other_counts["notifications"] == 1
    assert other_counts["price_alerts"] == 1
    assert other_counts["investment_portfolios"] == 1
    assert _login(client, "other").status_code == 200

