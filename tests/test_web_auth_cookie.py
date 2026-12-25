"""HttpOnly refresh cookie cho Website (TASK 03 — WEB10) — test offline SQLite.

Bảo đảm:
- Website bản mới (`X-SM-Auth-Mode: cookie`) nhận refresh token trong cookie
  HttpOnly/SameSite, JSON **không** chứa refresh token.
- Android / Website cũ (không gửi header) giữ nguyên hợp đồng cũ.
- Cookie refresh bắt buộc CSRF double-submit; rotation + reuse detection vẫn chạy.
- Logout/xoá tài khoản xoá cookie; security headers được gắn.
"""

from __future__ import annotations

from app.core.security import password_hash
from app.models.models import User

PWD = "Secret123!"
COOKIE_HEADERS = {"X-SM-Auth-Mode": "cookie"}
REFRESH_COOKIE = "sm_refresh"
CSRF_COOKIE = "sm_csrf"


def _create_user(session_factory, username: str) -> int:
    db = session_factory()
    try:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=password_hash.hash(PWD),
            full_name=f"{username.title()} Name",
            role="user",
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return int(user.id)
    finally:
        db.close()


def _login(client, username: str, headers: dict | None = None):
    return client.post(
        "/api/auth/login",
        data={"username": username, "password": PWD},
        headers=headers or {},
    )


def _set_cookie_header(response, name: str) -> str:
    for value in response.headers.get_list("set-cookie"):
        if value.startswith(f"{name}="):
            return value
    return ""


def test_login_cookie_mode_sets_httponly_cookie_and_hides_refresh_token(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "webuser")

    response = _login(client, "webuser", COOKIE_HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["access_token"]
    assert "refresh_token" not in body
    assert body["web_auth"]["cookie"] is True
    assert body["web_auth"]["csrf_header"] == "X-CSRF-Token"

    refresh_header = _set_cookie_header(response, REFRESH_COOKIE)
    assert refresh_header, "Thiếu Set-Cookie sm_refresh"
    assert "HttpOnly" in refresh_header
    assert "Path=/api/auth" in refresh_header
    assert "samesite=lax" in refresh_header.lower()

    csrf_header = _set_cookie_header(response, CSRF_COOKIE)
    assert csrf_header, "Thiếu Set-Cookie sm_csrf"
    assert "HttpOnly" not in csrf_header  # JS cần đọc để gửi header double-submit
    assert "Path=/" in csrf_header


def test_login_without_cookie_mode_is_unchanged_for_android(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "androiduser")

    response = _login(client, "androiduser")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["refresh_token"]
    assert "web_auth" not in body
    assert not _set_cookie_header(response, REFRESH_COOKIE)


def test_cookie_refresh_requires_csrf_header(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "csrfuser")

    assert _login(client, "csrfuser", COOKIE_HEADERS).status_code == 200

    missing = client.post("/api/auth/refresh", json={}, headers=COOKIE_HEADERS)
    assert missing.status_code == 403
    assert missing.json()["detail"] == "CSRF token không hợp lệ"

    wrong = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": "not-the-cookie-value"},
    )
    assert wrong.status_code == 403

    # Thiếu hẳn cookie phiên ⇒ 401 (không phải 500).
    client.cookies.clear()
    assert client.post("/api/auth/refresh", json={}, headers=COOKIE_HEADERS).status_code == 401


def test_cookie_refresh_rotates_cookie_and_keeps_reuse_detection(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "rotateuser")

    login = _login(client, "rotateuser", COOKIE_HEADERS)
    assert login.status_code == 200
    old_refresh = client.cookies.get(REFRESH_COOKIE)
    csrf = client.cookies.get(CSRF_COOKIE)
    assert old_refresh and csrf

    rotated = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf},
    )
    assert rotated.status_code == 200, rotated.text
    body = rotated.json()
    assert body["access_token"]
    assert "refresh_token" not in body  # không lộ token cho JS
    assert body["web_auth"]["cookie"] is True

    new_refresh = client.cookies.get(REFRESH_COOKIE)
    assert new_refresh and new_refresh != old_refresh

    # Access token mới dùng được ngay.
    me = client.get(
        "/api/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"}
    )
    assert me.status_code == 200
    assert me.json()["username"] == "rotateuser"

    # Cookie cũ (đã rotate) bị từ chối ⇒ reuse detection vẫn hoạt động.
    client.cookies.clear()
    client.cookies.set(REFRESH_COOKIE, old_refresh, path="/api/auth")
    client.cookies.set(CSRF_COOKIE, csrf, path="/")
    reuse = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf},
    )
    assert reuse.status_code == 401


def test_cookie_logout_revokes_session_and_clears_cookies(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "logoutuser")

    login = _login(client, "logoutuser", COOKIE_HEADERS)
    assert login.status_code == 200
    csrf = client.cookies.get(CSRF_COOKIE)
    refresh_value = client.cookies.get(REFRESH_COOKIE)
    access = login.json()["access_token"]

    # Không có CSRF ⇒ từ chối (cookie phiên vẫn còn).
    assert client.post("/api/auth/logout", json={}, headers=COOKIE_HEADERS).status_code == 403

    out = client.post(
        "/api/auth/logout",
        json={},
        headers={
            **COOKIE_HEADERS,
            "X-CSRF-Token": csrf,
            "Authorization": f"Bearer {access}",
        },
    )
    assert out.status_code == 200, out.text
    assert out.json()["revoked"] is True

    clearing = _set_cookie_header(out, REFRESH_COOKIE)
    assert clearing and ("Max-Age=0" in clearing or "expires=" in clearing.lower())

    # Refresh token cũ không dùng lại được sau logout.
    client.cookies.clear()
    client.cookies.set(REFRESH_COOKIE, refresh_value, path="/api/auth")
    client.cookies.set(CSRF_COOKIE, csrf, path="/")
    after = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf},
    )
    assert after.status_code == 401


def test_body_token_flow_still_works_while_cookie_mode_enabled(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "mixeduser")

    login = _login(client, "mixeduser")
    refresh1 = login.json()["refresh_token"]

    rotated = client.post("/api/auth/refresh", json={"refresh_token": refresh1})
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["refresh_token"]


def test_refresh_without_body_or_cookie_mode_returns_422(api_client):
    client, _ = api_client
    response = client.post("/api/auth/refresh", json={})
    assert response.status_code == 422


def test_security_headers_and_no_store_on_private_endpoints(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "headeruser")

    public = client.get("/")
    assert public.status_code == 200
    assert public.headers["X-Content-Type-Options"] == "nosniff"
    assert public.headers["X-Frame-Options"] == "DENY"
    assert public.headers["Referrer-Policy"] == "no-referrer"
    assert "default-src 'none'" in public.headers["Content-Security-Policy"]
    assert "Permissions-Policy" in public.headers

    login = _login(client, "headeruser")
    assert login.status_code == 200
    assert login.headers.get("Cache-Control") == "no-store"
    assert "Cookie" in login.headers.get("Vary", "")

    unauthenticated = client.get("/api/auth/me")
    assert unauthenticated.headers.get("Cache-Control") == "no-store"


