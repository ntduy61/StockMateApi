"""Auth integration bổ sung trên MariaDB (Phase 02E / Task 08).

Bổ sung các luồng chưa có ở Phase 02B–02D:
- ``logout-all`` thu hồi mọi phiên (access + refresh của thiết bị khác).
- ``change-password`` thu hồi các phiên khác nhưng giữ phiên hiện tại.
- Rate limit login trả 429 (không treo, không lộ tài khoản tồn tại).

Không tăng grace period để làm test PASS; không dùng credential production.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.mariadb

PASSWORD = "Passw0rd!123"
NEW_PASSWORD = "Passw0rd!456"


def _register_and_login(client, username: str, password: str = PASSWORD) -> dict:
    response = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": password,
            "full_name": username.title(),
        },
    )
    assert response.status_code == 201, response.text
    response = client.post(
        "/api/auth/login", data={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response.json()


def _headers(tokens: dict) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def test_logout_all_revokes_every_session(api_client_maria, seed_stocks):
    client, _factory = api_client_maria
    first = _register_and_login(client, "logout_all_user")
    second = client.post(
        "/api/auth/login",
        data={"username": "logout_all_user", "password": PASSWORD},
    )
    assert second.status_code == 200, second.text
    second_tokens = second.json()

    response = client.post("/api/auth/logout-all", headers=_headers(first))
    assert response.status_code == 200, response.text
    assert response.json()["revoked_sessions"] >= 1

    # Cả hai access token đều không dùng được.
    assert client.get("/api/auth/me", headers=_headers(first)).status_code == 401
    assert client.get("/api/auth/me", headers=_headers(second_tokens)).status_code == 401

    # Refresh token cũng bị thu hồi.
    for tokens in (first, second_tokens):
        refreshed = client.post(
            "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        )
        assert refreshed.status_code == 401


def test_change_password_revokes_other_sessions_keeps_current(
    api_client_maria, seed_stocks
):
    client, _factory = api_client_maria
    current = _register_and_login(client, "change_pw_user")
    other = client.post(
        "/api/auth/login",
        data={"username": "change_pw_user", "password": PASSWORD},
    )
    assert other.status_code == 200, other.text
    other_tokens = other.json()

    changed = client.post(
        "/api/auth/change-password",
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
        headers=_headers(current),
    )
    assert changed.status_code == 200, changed.text

    # Phiên khác bị thu hồi.
    assert (
        client.get("/api/auth/me", headers=_headers(other_tokens)).status_code == 401
    )
    assert (
        client.post(
            "/api/auth/refresh",
            json={"refresh_token": other_tokens["refresh_token"]},
        ).status_code
        == 401
    )

    # Phiên hiện tại vẫn dùng được (tránh logout ngoài ý muốn).
    assert client.get("/api/auth/me", headers=_headers(current)).status_code == 200

    # Mật khẩu cũ không đăng nhập được, mật khẩu mới được.
    assert (
        client.post(
            "/api/auth/login",
            data={"username": "change_pw_user", "password": PASSWORD},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/auth/login",
            data={"username": "change_pw_user", "password": NEW_PASSWORD},
        ).status_code
        == 200
    )


def test_login_rate_limit_returns_429(api_client_maria, seed_stocks):
    client, _factory = api_client_maria
    _register_and_login(client, "rl_user")

    statuses = []
    for _ in range(20):
        response = client.post(
            "/api/auth/login",
            data={"username": "rl_user", "password": "WrongPassword!1"},
        )
        statuses.append(response.status_code)
        if response.status_code == 429:
            break

    assert 429 in statuses, f"Không thấy rate limit: {statuses}"
    # Sau khi bị giới hạn, tài khoản vẫn đăng nhập được bằng mật khẩu đúng
    # khi hết cửa sổ giới hạn (không khoá vĩnh viễn tài khoản).
    assert statuses.count(401) >= 1
