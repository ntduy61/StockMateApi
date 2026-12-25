"""Cookie HttpOnly riêng cho trang quản trị (ADMIN02) — test offline SQLite.

Bảo đảm:

- ``/api/auth/admin/login`` chỉ cấp phiên cho ``role='admin'``; trả access token
  và **không bao giờ** trả refresh token trong JSON.
- Cookie quản trị riêng: ``sm_admin_refresh`` (HttpOnly, Path=/api/auth/admin) +
  ``sm_admin_csrf``; không đặt/đọc/xoá cookie Website ``sm_refresh``/``sm_csrf``.
- Refresh quản trị bắt buộc CSRF riêng; rotation + reuse detection vẫn chạy;
  bị hạ quyền/khoá ⇒ phiên bị thu hồi + xoá cookie.
- Cách ly: dùng chung một "trình duyệt" (cùng cookie jar) đăng nhập cả Website
  và Admin ⇒ cookie/phiên độc lập; logout Admin không thu hồi phiên Website.
"""

from __future__ import annotations

from app.core.admin_auth_cookies import derive_admin_csrf_token
from app.core.security import password_hash
from app.core.web_auth_cookies import derive_csrf_token
from app.models.models import User, UserSession

PWD = "AdminSecret123!"
ADMIN_REFRESH = "sm_admin_refresh"
ADMIN_CSRF = "sm_admin_csrf"
WEB_REFRESH = "sm_refresh"
WEB_CSRF = "sm_csrf"
WEB_COOKIE_HEADERS = {"X-SM-Auth-Mode": "cookie"}


def _create_user(
    session_factory,
    username: str,
    *,
    role: str = "admin",
    is_active: bool = True,
) -> int:
    db = session_factory()
    try:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=password_hash.hash(PWD),
            full_name=f"{username.title()} Name",
            role=role,
            is_active=is_active,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return int(user.id)
    finally:
        db.close()


def _set_cookie_header(response, name: str) -> str:
    for value in response.headers.get_list("set-cookie"):
        if value.startswith(f"{name}="):
            return value
    return ""


def _admin_login(client, username: str):
    return client.post(
        "/api/auth/admin/login",
        data={"username": username, "password": PWD},
    )


def _web_login(client, username: str):
    return client.post(
        "/api/auth/login",
        data={"username": username, "password": PWD},
        headers=WEB_COOKIE_HEADERS,
    )


def _session_rows(session_factory) -> list[UserSession]:
    from sqlalchemy import select

    db = session_factory()
    try:
        return list(db.scalars(select(UserSession)).all())
    finally:
        db.close()


# ------------------------------------------------------------------ đăng nhập
def test_admin_login_sets_own_httponly_cookie_and_no_refresh_token_in_body(api_client):
    client, factory = api_client
    _create_user(factory, "admin_login_ok", role="admin")

    response = _admin_login(client, "admin_login_ok")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["access_token"]
    assert "refresh_token" not in body  # JS không bao giờ giữ refresh token quản trị
    assert body["admin_auth"] == {"cookie": True, "csrf_header": "X-SM-Admin-CSRF"}

    refresh_header = _set_cookie_header(response, ADMIN_REFRESH)
    assert refresh_header, "Thiếu Set-Cookie sm_admin_refresh"
    assert "HttpOnly" in refresh_header
    assert "Path=/api/auth/admin" in refresh_header
    assert "samesite=lax" in refresh_header.lower()

    csrf_header = _set_cookie_header(response, ADMIN_CSRF)
    assert csrf_header, "Thiếu Set-Cookie sm_admin_csrf"
    assert "HttpOnly" not in csrf_header  # JS đọc để gửi header riêng
    assert "Path=/" in csrf_header

    # Không đặt cookie của Website.
    assert not _set_cookie_header(response, WEB_REFRESH)
    assert not _set_cookie_header(response, WEB_CSRF)

    # Phiên được ghi nhận thiết bị mặc định "StockMate Admin".
    rows = _session_rows(factory)
    assert len(rows) == 1
    assert rows[0].device_name == "StockMate Admin"
    assert rows[0].revoked_at is None

    me = client.get(
        "/api/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"}
    )
    assert me.status_code == 200
    assert me.json()["role"] == "admin"


def test_admin_login_rejects_normal_user_without_session_or_cookie(api_client):
    client, factory = api_client
    _create_user(factory, "normal_login_denied", role="user")

    response = _admin_login(client, "normal_login_denied")
    assert response.status_code == 403
    assert "không có quyền truy cập trang quản trị" in response.json()["detail"]
    assert not _set_cookie_header(response, ADMIN_REFRESH)
    assert not _set_cookie_header(response, ADMIN_CSRF)
    assert _session_rows(factory) == []


def test_admin_login_rejects_inactive_admin_and_wrong_password(api_client):
    client, factory = api_client
    _create_user(factory, "inactive_admin_login", role="admin", is_active=False)
    _create_user(factory, "wrong_pwd_admin", role="admin")

    assert _admin_login(client, "inactive_admin_login").status_code == 401
    wrong = client.post(
        "/api/auth/admin/login",
        data={"username": "wrong_pwd_admin", "password": "not-the-real-password"},
    )
    assert wrong.status_code == 401
    assert _admin_login(client, "missing_admin_user").status_code == 401
    assert _session_rows(factory) == []


# -------------------------------------------------------------------- refresh
def test_admin_refresh_requires_csrf_and_rotates_cookie(api_client):
    client, factory = api_client
    _create_user(factory, "admin_refresh_ok", role="admin")

    assert _admin_login(client, "admin_refresh_ok").status_code == 200
    old_refresh = client.cookies.get(ADMIN_REFRESH)
    csrf = client.cookies.get(ADMIN_CSRF)
    assert old_refresh and csrf
    assert csrf == derive_admin_csrf_token(old_refresh)

    missing = client.post("/api/auth/admin/refresh", json={})
    assert missing.status_code == 403
    assert missing.json()["detail"] == "CSRF token không hợp lệ"

    wrong = client.post(
        "/api/auth/admin/refresh",
        json={},
        headers={"X-SM-Admin-CSRF": "not-the-cookie-value"},
    )
    assert wrong.status_code == 403

    rotated = client.post(
        "/api/auth/admin/refresh",
        json={},
        headers={"X-SM-Admin-CSRF": csrf},
    )
    assert rotated.status_code == 200, rotated.text
    body = rotated.json()
    assert body["access_token"]
    assert "refresh_token" not in body
    assert body["admin_auth"]["cookie"] is True

    new_refresh = client.cookies.get(ADMIN_REFRESH)
    new_csrf = client.cookies.get(ADMIN_CSRF)
    assert new_refresh and new_refresh != old_refresh
    assert new_csrf and new_csrf != csrf

    # Cookie cũ (đã rotate) ⇒ 401 + reuse detection vẫn hoạt động.
    client.cookies.clear()
    client.cookies.set(ADMIN_REFRESH, old_refresh, path="/api/auth/admin")
    client.cookies.set(ADMIN_CSRF, csrf, path="/")
    reuse = client.post(
        "/api/auth/admin/refresh", json={}, headers={"X-SM-Admin-CSRF": csrf}
    )
    assert reuse.status_code == 401
    assert _set_cookie_header(reuse, ADMIN_REFRESH), "Thiếu Set-Cookie xoá cookie"
    rows = _session_rows(factory)
    assert rows and rows[0].revoked_at is not None


def test_admin_refresh_revokes_when_role_demoted_or_account_locked(api_client):
    client, factory = api_client
    user_id = _create_user(factory, "admin_demoted", role="admin")

    assert _admin_login(client, "admin_demoted").status_code == 200
    csrf = client.cookies.get(ADMIN_CSRF)

    # Hạ quyền trong DB ⇒ refresh quản trị bị từ chối + thu hồi phiên.
    db = factory()
    try:
        user = db.get(User, user_id)
        user.role = "user"
        db.commit()
    finally:
        db.close()

    denied = client.post(
        "/api/auth/admin/refresh", json={}, headers={"X-SM-Admin-CSRF": csrf}
    )
    assert denied.status_code == 403
    assert _set_cookie_header(denied, ADMIN_REFRESH)
    rows = _session_rows(factory)
    assert rows[0].revoked_at is not None
    assert rows[0].revoked_reason == "not_admin"

    # Khoá tài khoản ⇒ refresh 401 + xoá cookie.
    user_id2 = _create_user(factory, "admin_locked", role="admin")
    client.cookies.clear()
    assert _admin_login(client, "admin_locked").status_code == 200
    csrf2 = client.cookies.get(ADMIN_CSRF)
    db = factory()
    try:
        user = db.get(User, user_id2)
        user.is_active = False
        db.commit()
    finally:
        db.close()

    locked = client.post(
        "/api/auth/admin/refresh", json={}, headers={"X-SM-Admin-CSRF": csrf2}
    )
    assert locked.status_code == 401
    assert _set_cookie_header(locked, ADMIN_REFRESH)


# --------------------------------------------------------------------- logout
def test_admin_logout_revokes_session_and_clears_admin_cookies(api_client):
    client, factory = api_client
    _create_user(factory, "admin_logout_ok", role="admin")

    login = _admin_login(client, "admin_logout_ok")
    assert login.status_code == 200
    access = login.json()["access_token"]
    old_refresh = client.cookies.get(ADMIN_REFRESH)
    csrf = client.cookies.get(ADMIN_CSRF)

    # Không có Bearer + thiếu CSRF ⇒ 403.
    anon = client.post("/api/auth/admin/logout", json={})
    assert anon.status_code == 403

    # Có Bearer ⇒ thu hồi đúng phiên + xoá cookie quản trị.
    out = client.post(
        "/api/auth/admin/logout",
        json={},
        headers={"Authorization": f"Bearer {access}", "X-SM-Admin-CSRF": csrf},
    )
    assert out.status_code == 200, out.text
    assert out.json()["revoked"] is True
    assert "Max-Age=0" in _set_cookie_header(out, ADMIN_REFRESH) or _set_cookie_header(
        out, ADMIN_REFRESH
    )
    assert _set_cookie_header(out, ADMIN_CSRF)

    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access}"})
    assert me.status_code == 401

    # Refresh bằng cookie cũ ⇒ 401 (đã thu hồi).
    client.cookies.clear()
    client.cookies.set(ADMIN_REFRESH, old_refresh, path="/api/auth/admin")
    client.cookies.set(ADMIN_CSRF, csrf, path="/")
    reuse = client.post(
        "/api/auth/admin/refresh", json={}, headers={"X-SM-Admin-CSRF": csrf}
    )
    assert reuse.status_code == 401
    assert all(row.revoked_at is not None for row in _session_rows(factory))


def test_admin_logout_without_bearer_uses_cookie_and_csrf(api_client):
    client, factory = api_client
    _create_user(factory, "admin_logout_cookie", role="admin")
    assert _admin_login(client, "admin_logout_cookie").status_code == 200
    csrf = client.cookies.get(ADMIN_CSRF)

    out = client.post(
        "/api/auth/admin/logout", json={}, headers={"X-SM-Admin-CSRF": csrf}
    )
    assert out.status_code == 200, out.text
    assert out.json()["revoked"] is True
    assert _set_cookie_header(out, ADMIN_REFRESH)
    assert all(row.revoked_at is not None for row in _session_rows(factory))


# ------------------------------------------- cách ly Admin ↔ Website cùng trình duyệt
def test_admin_and_website_sessions_are_isolated_in_same_browser(api_client):
    client, factory = api_client
    _create_user(factory, "admin_iso", role="admin")
    _create_user(factory, "webuser_iso", role="user")

    # 1) Đăng nhập Website (cookie mode) và Admin trong CÙNG cookie jar.
    web_login = _web_login(client, "webuser_iso")
    assert web_login.status_code == 200, web_login.text
    admin_login = _admin_login(client, "admin_iso")
    assert admin_login.status_code == 200, admin_login.text

    assert client.cookies.get(WEB_REFRESH)
    assert client.cookies.get(ADMIN_REFRESH)
    assert client.cookies.get(WEB_CSRF)
    assert client.cookies.get(ADMIN_CSRF)
    assert client.cookies.get(WEB_CSRF) != client.cookies.get(ADMIN_CSRF)

    # 2) Refresh Website ⇒ trả đúng tài khoản Website (không phải admin).
    web_refresh = client.post(
        "/api/auth/refresh",
        json={},
        headers={**WEB_COOKIE_HEADERS, "X-CSRF-Token": client.cookies.get(WEB_CSRF)},
    )
    assert web_refresh.status_code == 200, web_refresh.text
    web_me = client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {web_refresh.json()['access_token']}"},
    )
    assert web_me.json()["username"] == "webuser_iso"
    assert web_me.json()["role"] == "user"

    # 3) Refresh Admin ⇒ trả đúng tài khoản admin.
    admin_refresh = client.post(
        "/api/auth/admin/refresh",
        json={},
        headers={"X-SM-Admin-CSRF": client.cookies.get(ADMIN_CSRF)},
    )
    assert admin_refresh.status_code == 200, admin_refresh.text
    admin_me = client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {admin_refresh.json()['access_token']}"},
    )
    assert admin_me.json()["username"] == "admin_iso"
    assert admin_me.json()["role"] == "admin"

    # 4) CSRF của Website không dùng được cho endpoint Admin (và ngược lại).
    cross = client.post(
        "/api/auth/admin/refresh",
        json={},
        headers={"X-SM-Admin-CSRF": client.cookies.get(WEB_CSRF)},
    )
    assert cross.status_code == 403
    cross_web = client.post(
        "/api/auth/refresh",
        json={},
        headers={**WEB_COOKIE_HEADERS, "X-CSRF-Token": client.cookies.get(ADMIN_CSRF)},
    )
    assert cross_web.status_code == 403

    # 5) Logout Admin ⇒ KHÔNG thu hồi phiên Website, KHÔNG xoá cookie Website.
    admin_logout = client.post(
        "/api/auth/admin/logout",
        json={},
        headers={
            "Authorization": f"Bearer {admin_refresh.json()['access_token']}",
            "X-SM-Admin-CSRF": client.cookies.get(ADMIN_CSRF),
        },
    )
    assert admin_logout.status_code == 200
    assert client.cookies.get(WEB_REFRESH)
    assert client.cookies.get(WEB_CSRF)

    web_refresh_after = client.post(
        "/api/auth/refresh",
        json={},
        headers={**WEB_COOKIE_HEADERS, "X-CSRF-Token": client.cookies.get(WEB_CSRF)},
    )
    assert web_refresh_after.status_code == 200, web_refresh_after.text


def test_admin_refresh_ignores_website_cookie(api_client):
    client, factory = api_client
    _create_user(factory, "web_only_iso", role="user")
    assert _web_login(client, "web_only_iso").status_code == 200
    web_csrf = client.cookies.get(WEB_CSRF)

    # Chỉ có cookie Website ⇒ endpoint admin trả 401 (không đọc sm_refresh).
    response = client.post(
        "/api/auth/admin/refresh", json={}, headers={"X-SM-Admin-CSRF": web_csrf}
    )
    assert response.status_code == 401

    # Phiên Website vẫn hoạt động bình thường.
    web_refresh = client.post(
        "/api/auth/refresh",
        json={},
        headers={**WEB_COOKIE_HEADERS, "X-CSRF-Token": client.cookies.get(WEB_CSRF)},
    )
    assert web_refresh.status_code == 200


def test_admin_csrf_is_bound_to_admin_context(settings_env):
    settings_env()
    token = "same-refresh-token-value"
    assert derive_admin_csrf_token(token) != derive_csrf_token(token)




