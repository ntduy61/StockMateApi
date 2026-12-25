"""An toàn cookie/CSRF/Origin/logout (WEB10.1 — TASK 01) — test offline SQLite.

Bảo đảm các release blocker kỹ thuật đã được xử lý:

- CSRF gắn với phiên (HMAC theo refresh token) — không chỉ double-submit.
- Origin/Referer phải nằm trong danh sách CORS origin đã phê duyệt.
- Response 401 ở nhánh cookie **thực sự** gửi ``Set-Cookie`` xoá cookie.
- Logout từ tab A (Bearer phiên A) không thu hồi/xoá cookie phiên B của tài
  khoản khác đang đăng nhập trong cùng trình duyệt.
- Logout-all / xoá tài khoản chỉ xoá cookie thuộc đúng tài khoản đó.
- Xoá tài khoản xoá luôn ``user_session_token_history``.
- ``WEB_AUTH_COOKIE_DOMAIN`` sai định dạng bị từ chối.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.core.security import password_hash
from app.core.web_auth_cookies import derive_csrf_token
from app.models.models import User, UserSession, UserSessionTokenHistory

PWD = "Secret123!"
COOKIE_HEADERS = {"X-SM-Auth-Mode": "cookie"}
ALLOWED_ORIGIN = "https://stockmate.io.vn"
EVIL_ORIGIN = "https://evil.example"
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


def _has_cookie_clearing(response, name: str) -> bool:
    """Có ``Set-Cookie`` xoá cookie ``name`` (Max-Age=0 hoặc expires quá khứ)."""
    header = _set_cookie_header(response, name)
    if not header:
        return False
    lowered = header.lower()
    return "max-age=0" in lowered or "expires=" in lowered


def _apply_cookie_state(client, refresh_value: str) -> str:
    csrf = derive_csrf_token(refresh_value)
    client.cookies.clear()
    client.cookies.set(REFRESH_COOKIE, refresh_value, path="/api/auth")
    client.cookies.set(CSRF_COOKIE, csrf, path="/")
    return csrf


# --------------------------------------------------------------------- CSRF
def test_csrf_must_match_session_refresh_token(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "csrfbind")
    assert _login(client, "csrfbind", COOKIE_HEADERS).status_code == 200

    refresh_value = client.cookies.get(REFRESH_COOKIE)
    forged = "forged-but-equal-everywhere"
    client.cookies.set(CSRF_COOKIE, forged, path="/")
    response = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": forged},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF token không hợp lệ"

    # CSRF hợp lệ của phiên khác (suy ra từ refresh token khác) cũng bị từ chối.
    other_csrf = derive_csrf_token("other-refresh-token")
    client.cookies.set(CSRF_COOKIE, other_csrf, path="/")
    mismatch = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": other_csrf},
    )
    assert mismatch.status_code == 403
    assert refresh_value  # phiên vẫn còn trên client


# -------------------------------------------------------------------- Origin
def test_cookie_requests_reject_untrusted_origin(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "originuser")
    assert _login(client, "originuser", COOKIE_HEADERS).status_code == 200
    csrf = client.cookies.get(CSRF_COOKIE)

    refresh_blocked = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf, "Origin": EVIL_ORIGIN},
    )
    assert refresh_blocked.status_code == 403
    assert refresh_blocked.json()["detail"] == "Origin không được phép"

    logout_blocked = client.post(
        "/api/auth/logout",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf, "Origin": EVIL_ORIGIN},
    )
    assert logout_blocked.status_code == 403

    allowed = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf, "Origin": ALLOWED_ORIGIN},
    )
    assert allowed.status_code == 200, allowed.text


# ------------------------------------------------------------ 401 + Set-Cookie
def test_refresh_401_really_sends_cookie_clearing_headers(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "cookie401")
    login = _login(client, "cookie401", COOKIE_HEADERS)
    assert login.status_code == 200
    old_refresh = client.cookies.get(REFRESH_COOKIE)
    old_csrf = client.cookies.get(CSRF_COOKIE)

    # Xoay một lần (token cũ vào lịch sử) rồi dùng lại token cũ ⇒ 401.
    assert (
        client.post(
            "/api/auth/refresh",
            json={},
            headers={**COOKIE_HEADERS, "X-CSRF-Token": old_csrf},
        ).status_code
        == 200
    )
    _apply_cookie_state(client, old_refresh)

    reuse = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": old_csrf},
    )
    assert reuse.status_code == 401
    # Raise HTTPException thường sẽ mất cookie ⇒ khẳng định có Set-Cookie thật.
    assert _has_cookie_clearing(reuse, REFRESH_COOKIE), reuse.headers.get_list(
        "set-cookie"
    )
    assert _has_cookie_clearing(reuse, CSRF_COOKIE)

    # Thiếu hẳn cookie phiên cũng trả 401 kèm xoá cookie CSRF còn sót.
    client.cookies.clear()
    client.cookies.set(CSRF_COOKIE, "orphan", path="/")
    missing = client.post("/api/auth/refresh", json={}, headers=COOKIE_HEADERS)
    assert missing.status_code == 401
    assert _has_cookie_clearing(missing, REFRESH_COOKIE)
    assert _has_cookie_clearing(missing, CSRF_COOKIE)


# --------------------------------------------- tab A logout không thu hồi B
def test_logout_from_tab_a_does_not_revoke_tab_b_session(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "accounta")
    _create_user(session_factory, "accountb")

    login_a = _login(client, "accounta", COOKIE_HEADERS)
    assert login_a.status_code == 200
    access_a = login_a.json()["access_token"]
    refresh_a = client.cookies.get(REFRESH_COOKIE)
    csrf_a = client.cookies.get(CSRF_COOKIE)
    assert csrf_a == derive_csrf_token(refresh_a)

    login_b = _login(client, "accountb", COOKIE_HEADERS)
    assert login_b.status_code == 200
    access_b = login_b.json()["access_token"]
    refresh_b = client.cookies.get(REFRESH_COOKIE)
    csrf_b = client.cookies.get(CSRF_COOKIE)
    assert refresh_b != refresh_a

    # Tab A gửi logout kèm Bearer phiên A trong khi cookie trình duyệt là của B.
    out = client.post(
        "/api/auth/logout",
        json={},
        headers={
            **COOKIE_HEADERS,
            "X-CSRF-Token": csrf_b,
            "Origin": ALLOWED_ORIGIN,
            "Authorization": f"Bearer {access_a}",
        },
    )
    assert out.status_code == 200, out.text
    assert out.json()["revoked"] is True
    # Cookie của B KHÔNG bị xoá ⇒ không làm mất phiên B.
    assert not _has_cookie_clearing(out, REFRESH_COOKIE), out.headers.get_list(
        "set-cookie"
    )

    # Access A bị thu hồi; B vẫn dùng được và refresh được bằng cookie B.
    me_a = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_a}"})
    assert me_a.status_code == 401
    me_b = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_b}"})
    assert me_b.status_code == 200
    assert me_b.json()["username"] == "accountb"

    _apply_cookie_state(client, refresh_b)
    refreshed_b = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf_b},
    )
    assert refreshed_b.status_code == 200, refreshed_b.text


def test_logout_all_from_account_a_keeps_cookie_of_account_b(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "logoutalla")
    _create_user(session_factory, "logoutallb")

    login_a = _login(client, "logoutalla", COOKIE_HEADERS)
    assert login_a.status_code == 200
    access_a = login_a.json()["access_token"]

    login_b = _login(client, "logoutallb", COOKIE_HEADERS)
    assert login_b.status_code == 200
    refresh_b = client.cookies.get(REFRESH_COOKIE)
    csrf_b = client.cookies.get(CSRF_COOKIE)

    out = client.post(
        "/api/auth/logout-all",
        json={},
        headers={
            **COOKIE_HEADERS,
            "Authorization": f"Bearer {access_a}",
            "Origin": ALLOWED_ORIGIN,
        },
    )
    assert out.status_code == 200, out.text
    assert not _has_cookie_clearing(out, REFRESH_COOKIE)

    _apply_cookie_state(client, refresh_b)
    still = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf_b},
    )
    assert still.status_code == 200, still.text


# ------------------------------------- xoá tài khoản + lịch sử token
def test_delete_account_removes_session_token_history(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "deleteuser")

    login = _login(client, "deleteuser")
    assert login.status_code == 200
    access = login.json()["access_token"]
    refresh = login.json()["refresh_token"]

    # Rotate vài lần để chắc chắn có bản ghi user_session_token_history.
    for _ in range(2):
        rotated = client.post("/api/auth/refresh", json={"refresh_token": refresh})
        assert rotated.status_code == 200
        access = rotated.json()["access_token"]
        refresh = rotated.json()["refresh_token"]

    db = session_factory()
    try:
        before_history = db.scalar(
            select(func.count()).select_from(UserSessionTokenHistory)
        )
        assert int(before_history or 0) >= 2
    finally:
        db.close()

    deleted = client.request(
        "DELETE",
        "/api/auth/me",
        json={"password": PWD},
        headers={"Authorization": f"Bearer {access}"},
    )
    assert deleted.status_code == 200, deleted.text

    db = session_factory()
    try:
        assert db.scalar(select(func.count()).select_from(UserSessionTokenHistory)) == 0
        assert db.scalar(select(func.count()).select_from(UserSession)) == 0
    finally:
        db.close()


def test_delete_account_keeps_other_account_cookie(api_client):
    client, session_factory = api_client
    _create_user(session_factory, "delcooka")
    _create_user(session_factory, "delcookb")

    login_a = _login(client, "delcooka", COOKIE_HEADERS)
    assert login_a.status_code == 200
    access_a = login_a.json()["access_token"]

    login_b = _login(client, "delcookb", COOKIE_HEADERS)
    assert login_b.status_code == 200
    refresh_b = client.cookies.get(REFRESH_COOKIE)
    csrf_b = client.cookies.get(CSRF_COOKIE)

    deleted = client.request(
        "DELETE",
        "/api/auth/me",
        json={"password": PWD},
        headers={
            **COOKIE_HEADERS,
            "Authorization": f"Bearer {access_a}",
            "Origin": ALLOWED_ORIGIN,
        },
    )
    assert deleted.status_code == 200, deleted.text
    assert not _has_cookie_clearing(deleted, REFRESH_COOKIE)

    _apply_cookie_state(client, refresh_b)
    still = client.post(
        "/api/auth/refresh",
        json={},
        headers={**COOKIE_HEADERS, "X-CSRF-Token": csrf_b},
    )
    assert still.status_code == 200, still.text


# ------------------------------------------- logout với Bearer đã hết hạn
def test_logout_with_expired_bearer_still_targets_that_session(
    api_client, settings_env
):
    """Bearer hết hạn (chữ ký hợp lệ) vẫn được dùng để xác định đúng phiên."""
    from datetime import datetime, timedelta, timezone

    import jwt

    from app.core.security import JWT_ALGORITHM, JWT_SECRET_KEY

    client, session_factory = api_client
    user_id = _create_user(session_factory, "expiredbearer")
    login = _login(client, "expiredbearer", COOKIE_HEADERS)
    assert login.status_code == 200
    csrf = client.cookies.get(CSRF_COOKIE)

    db = session_factory()
    try:
        session_a = (
            db.scalars(select(UserSession).order_by(UserSession.id.desc())).first()
        )
    finally:
        db.close()
    assert session_a is not None

    expired = jwt.encode(
        {
            "sub": str(user_id),
            "role": "user",
            "typ": "access",
            "sid": str(session_a.id),
            "iat": datetime.now(timezone.utc) - timedelta(hours=2),
            "exp": datetime.now(timezone.utc) - timedelta(hours=1),
        },
        JWT_SECRET_KEY,
        algorithm=JWT_ALGORITHM,
    )

    out = client.post(
        "/api/auth/logout",
        json={},
        headers={
            **COOKIE_HEADERS,
            "X-CSRF-Token": csrf,
            "Origin": ALLOWED_ORIGIN,
            "Authorization": f"Bearer {expired}",
        },
    )
    assert out.status_code == 200, out.text
    assert out.json()["revoked"] is True
    assert _has_cookie_clearing(out, REFRESH_COOKIE)


# ------------------------------------------------------------- Domain config
@pytest.mark.parametrize(
    "bad_domain",
    [
        "https://stockmate.io.vn",
        "stockmate.io.vn:443",
        ".stockmate.io.vn/path",
        "localhost",
        "127.0.0.1",
        "bad domain",
    ],
)
def test_cookie_domain_config_rejects_invalid_values(settings_env, bad_domain):
    with pytest.raises(Exception):
        settings_env(WEB_AUTH_COOKIE_DOMAIN=bad_domain)


def test_cookie_domain_config_normalizes_valid_values(settings_env):
    settings = settings_env(WEB_AUTH_COOKIE_DOMAIN=" .StockMate.IO.vn ")
    assert settings.WEB_AUTH_COOKIE_DOMAIN == ".stockmate.io.vn"
    assert settings.safe_summary()["WEB_AUTH_COOKIE_DOMAIN_SET"] is True


def test_cookie_domain_is_emitted_when_configured(api_client, settings_env):
    settings_env(
        WEB_AUTH_COOKIE_DOMAIN=".stockmate.io.vn", WEB_AUTH_COOKIE_SECURE="true"
    )
    client, session_factory = api_client
    _create_user(session_factory, "domainuser")
    response = _login(client, "domainuser", COOKIE_HEADERS)
    assert response.status_code == 200, response.text
    header = _set_cookie_header(response, REFRESH_COOKIE)
    assert "Domain=.stockmate.io.vn" in header
    assert "Secure" in header

