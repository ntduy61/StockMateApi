"""Quản trị người dùng / trạng thái / phiên / nhật ký (ADMIN02) — test offline SQLite.

Bảo đảm các yêu cầu:

- Mọi API quản trị đều yêu cầu ``require_admin`` (401 anonymous / 403 user thường).
- Danh sách người dùng là dữ liệu thật từ DB: tìm kiếm, lọc trạng thái/quyền/
  ngày đăng ký, phân trang backend.
- Không trả ``password_hash`` / token / hash token qua API.
- Khóa tài khoản ⇒ thu hồi toàn bộ phiên; không tự khóa mình; không khóa admin
  cuối cùng; không xóa cứng tài khoản.
- Thu hồi 1 phiên / tất cả phiên; không hiển thị giá trị token.
- Nhật ký quản trị ghi khóa/mở khóa, sửa thông tin, thu hồi phiên — không chứa
  mật khẩu/token/secret; an toàn khi bảng chưa tồn tại.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app.core.security import create_access_token, password_hash
from app.models.models import AdminAuditLog, User, UserSession
from app.services.admin_users import AdminActionError, set_admin_user_active
from app.services.session_service import create_session, hash_refresh_token

PWD = "UserSecret123!"
ADMIN_HEADERS = {"Authorization": ""}  # thay bằng token thật trong từng test


def _insert_user(
    factory,
    username: str,
    *,
    role: str = "user",
    is_active: bool = True,
    full_name: str | None = None,
    email: str | None = None,
    created_at: str | None = None,
    last_login_at: str | None = None,
) -> int:
    db = factory()
    try:
        user = User(
            username=username,
            email=email or f"{username}@example.com",
            password_hash=password_hash.hash(PWD),
            full_name=full_name or f"{username.title()} Name",
            role=role,
            is_active=is_active,
        )
        if created_at is not None:
            user.created_at = datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S")
        if last_login_at is not None:
            user.last_login_at = datetime.strptime(last_login_at, "%Y-%m-%d %H:%M:%S")
        db.add(user)
        db.commit()
        db.refresh(user)
        return int(user.id)
    finally:
        db.close()


def _token_for(factory, username: str, *, with_session: bool = True) -> str:
    db = factory()
    try:
        user = db.scalar(select(User).where(User.username == username))
        assert user is not None
        if not with_session:
            return create_access_token(user)
        session, _raw = create_session(
            db, user, device_name="Test Device", user_agent="pytest", ip_address="127.0.0.1"
        )
        return create_access_token(user, session_id=int(session.id))
    finally:
        db.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _session_count(factory, user_id: int) -> int:
    db = factory()
    try:
        return len(
            list(
                db.scalars(
                    select(UserSession).where(UserSession.user_id == user_id)
                ).all()
            )
        )
    finally:
        db.close()


def _audit_rows(factory) -> list[AdminAuditLog]:
    db = factory()
    try:
        return list(db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id)).all())
    finally:
        db.close()


# ----------------------------------------------------------------- phân quyền
def test_admin_user_endpoints_require_authentication(api_client):
    client, factory = api_client
    target_id = _insert_user(factory, "anon_target")
    endpoints = [
        ("get", "/api/admin/users", {}),
        ("get", f"/api/admin/users/{target_id}", {}),
        ("patch", f"/api/admin/users/{target_id}", {"json": {"full_name": "X"}}),
        ("post", f"/api/admin/users/{target_id}/lock", {"json": {}}),
        ("post", f"/api/admin/users/{target_id}/unlock", {"json": {}}),
        ("get", f"/api/admin/users/{target_id}/sessions", {}),
        ("post", f"/api/admin/users/{target_id}/sessions/1/revoke", {"json": {}}),
        ("post", f"/api/admin/users/{target_id}/sessions/revoke-all", {"json": {}}),
        ("get", "/api/admin/audit-logs", {}),
    ]
    for method, path, kwargs in endpoints:
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 401, (
            f"{method.upper()} {path}: {response.status_code}"
        )


def test_admin_user_endpoints_forbid_normal_user(api_client):
    client, factory = api_client
    _insert_user(factory, "normal_actor", role="user")
    target_id = _insert_user(factory, "normal_target", role="user")
    token = _token_for(factory, "normal_actor")
    headers = _auth(token)

    endpoints = [
        ("get", "/api/admin/users", {}),
        ("get", f"/api/admin/users/{target_id}", {}),
        ("patch", f"/api/admin/users/{target_id}", {"json": {"full_name": "Hacked"}}),
        ("post", f"/api/admin/users/{target_id}/lock", {"json": {}}),
        ("post", f"/api/admin/users/{target_id}/unlock", {"json": {}}),
        ("get", f"/api/admin/users/{target_id}/sessions", {}),
        ("post", f"/api/admin/users/{target_id}/sessions/1/revoke", {"json": {}}),
        ("post", f"/api/admin/users/{target_id}/sessions/revoke-all", {"json": {}}),
        ("get", "/api/admin/audit-logs", {}),
    ]
    for method, path, kwargs in endpoints:
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 403, (
            f"{method.upper()} {path}: {response.status_code}"
        )
        assert "items" not in response.json()


# ------------------------------------------------------- danh sách người dùng
def _seed_users(factory) -> dict[str, int]:
    return {
        "admin_a": _insert_user(
            factory,
            "admin_a",
            role="admin",
            full_name="Nguyễn Quản Trị",
            email="admin_a@corp.example",
            created_at="2026-11-01 09:00:00",
            last_login_at="2026-12-18 08:00:00",
        ),
        "user_b": _insert_user(
            factory,
            "user_b",
            full_name="Trần Thị Bình",
            email="binhtt@example.com",
            created_at="2026-12-05 10:00:00",
            last_login_at="2026-12-19 07:30:00",
        ),
        "user_c": _insert_user(
            factory,
            "user_c",
            is_active=False,
            full_name="Lê Văn Cường",
            email="cuonglv@example.com",
            created_at="2026-12-10 11:00:00",
        ),
        "user_d": _insert_user(
            factory,
            "tester_d",
            full_name="Phạm Dũng",
            email="dungpm@example.com",
            created_at="2026-12-15 12:00:00",
        ),
    }


def test_admin_list_users_returns_real_data_with_pagination_and_no_secrets(api_client):
    client, factory = api_client
    _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    response = client.get(
        "/api/admin/users?page=1&page_size=2&sort_by=username&sort_order=asc",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["total"] == 4
    assert body["page"] == 1
    assert body["page_size"] == 2
    assert body["total_pages"] == 2
    assert len(body["items"]) == 2
    assert [item["username"] for item in body["items"]] == ["admin_a", "tester_d"]

    allowed_keys = {
        "id",
        "username",
        "email",
        "full_name",
        "role",
        "is_active",
        "created_at",
        "updated_at",
        "last_login_at",
        "active_sessions",
    }
    for item in body["items"]:
        assert set(item) == allowed_keys

    lowered = response.text.lower()
    for forbidden in ("password", "password_hash", "refresh_token", "token_hash"):
        assert forbidden not in lowered

    page2 = client.get(
        "/api/admin/users?page=2&page_size=2&sort_by=username&sort_order=asc",
        headers=headers,
    )
    assert [item["username"] for item in page2.json()["items"]] == ["user_b", "user_c"]


def test_admin_list_users_search_filters_and_date_range(api_client):
    client, factory = api_client
    _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    by_username = client.get("/api/admin/users?search=user_", headers=headers).json()
    assert sorted(item["username"] for item in by_username["items"]) == [
        "user_b",
        "user_c",
    ]

    by_email = client.get("/api/admin/users?search=binhtt@", headers=headers).json()
    assert [item["username"] for item in by_email["items"]] == ["user_b"]

    by_full_name = client.get(
        "/api/admin/users?search=qu%E1%BA%A3n%20tr%E1%BB%8B", headers=headers
    ).json()
    assert [item["username"] for item in by_full_name["items"]] == ["admin_a"]

    inactive = client.get("/api/admin/users?status=inactive", headers=headers).json()
    assert [item["username"] for item in inactive["items"]] == ["user_c"]

    active = client.get("/api/admin/users?status=active", headers=headers).json()
    assert sorted(item["username"] for item in active["items"]) == [
        "admin_a",
        "tester_d",
        "user_b",
    ]

    admins = client.get("/api/admin/users?role=admin", headers=headers).json()
    assert [item["username"] for item in admins["items"]] == ["admin_a"]

    ranged = client.get(
        "/api/admin/users?registered_from=2026-12-05&registered_to=2026-12-10",
        headers=headers,
    ).json()
    assert sorted(item["username"] for item in ranged["items"]) == ["user_b", "user_c"]

    invalid = client.get(
        "/api/admin/users?registered_from=2026-12-20&registered_to=2026-12-01",
        headers=headers,
    )
    assert invalid.status_code == 422


def test_admin_user_detail_returns_404_for_unknown_user(api_client):
    client, factory = api_client
    _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    detail = client.get("/api/admin/users/999999", headers=headers)
    assert detail.status_code == 404
    assert "password" not in detail.text.lower()


# ------------------------------------------------------------- sửa thông tin
def test_admin_update_user_changes_only_basic_info(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))
    before = _audit_rows(factory)

    response = client.patch(
        f"/api/admin/users/{ids['user_b']}",
        json={
            "full_name": "Trần Thị Bình (đã sửa)",
            "email": "BinhTT.New@Example.com",
            # Các trường sau KHÔNG được phép thay đổi qua API này:
            "role": "admin",
            "is_active": False,
            "username": "hacked",
            "password_hash": "x",
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] is True
    assert set(body["changed_fields"]) == {"full_name", "email"}
    user = body["user"]
    assert user["full_name"] == "Trần Thị Bình (đã sửa)"
    assert user["email"] == "binhtt.new@example.com"
    assert user["role"] == "user"  # không tự nâng quyền
    assert user["is_active"] is True
    assert user["username"] == "user_b"
    assert "password_hash" not in user

    db = factory()
    try:
        saved = db.get(User, ids["user_b"])
        assert saved.role == "user"
        assert saved.is_active is True
        assert saved.username == "user_b"
    finally:
        db.close()

    rows = _audit_rows(factory)
    assert len(rows) == len(before) + 1
    entry = rows[-1]
    assert entry.action == "user.update"
    assert entry.admin_username == "admin_a"
    assert entry.target_user_id == ids["user_b"]
    assert "password" not in (entry.details or "").lower()
    assert "hacked" not in (entry.details or "").lower()


def test_admin_update_user_rejects_duplicate_email_and_unknown_user(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    duplicate = client.patch(
        f"/api/admin/users/{ids['user_b']}",
        json={"email": "dungpm@example.com"},
        headers=headers,
    )
    assert duplicate.status_code == 409

    missing = client.patch(
        "/api/admin/users/999999", json={"full_name": "X"}, headers=headers
    )
    assert missing.status_code == 404

    no_change = client.patch(
        f"/api/admin/users/{ids['user_b']}",
        json={"full_name": "Trần Thị Bình"},
        headers=headers,
    )
    assert no_change.status_code == 200
    assert no_change.json()["changed"] is False


# --------------------------------------------------------- khóa / mở khóa
def _create_sessions_for(factory, username: str, count: int) -> list[str]:
    """Tạo ``count`` phiên đăng nhập cho user; trả danh sách refresh token raw."""
    db = factory()
    tokens: list[str] = []
    try:
        user = db.scalar(select(User).where(User.username == username))
        assert user is not None
        for index in range(count):
            _session, raw = create_session(
                db,
                user,
                device_name=f"Device {index + 1}",
                user_agent="okhttp/4.0",
                ip_address="127.0.0.1",
            )
            tokens.append(raw)
        return tokens
    finally:
        db.close()


def test_admin_lock_user_revokes_all_sessions_and_blocks_access(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    target_tokens = _create_sessions_for(factory, "user_b", 2)
    db = factory()
    try:
        target = db.get(User, ids["user_b"])
        active_session_id = int(
            db.scalar(
                select(UserSession.id).where(UserSession.user_id == ids["user_b"])
            )
        )
        target_access = create_access_token(target, session_id=active_session_id)
    finally:
        db.close()

    assert client.get("/api/auth/me", headers=_auth(target_access)).status_code == 200
    assert _session_count(factory, ids["user_b"]) == 2

    locked = client.post(
        f"/api/admin/users/{ids['user_b']}/lock", json={}, headers=headers
    )
    assert locked.status_code == 200, locked.text
    body = locked.json()
    assert body["changed"] is True
    assert body["user"]["is_active"] is False
    assert body["revoked_sessions"] == 2
    assert body["action"] == "user.lock"

    # Access token cũ không dùng được; refresh token cũ cũng bị thu hồi.
    assert client.get("/api/auth/me", headers=_auth(target_access)).status_code == 401
    for raw in target_tokens:
        refresh = client.post("/api/auth/refresh", json={"refresh_token": raw})
        assert refresh.status_code == 401

    db = factory()
    try:
        sessions = list(
            db.scalars(
                select(UserSession).where(UserSession.user_id == ids["user_b"])
            ).all()
        )
        assert all(session.revoked_at is not None for session in sessions)
        assert all(session.revoked_reason == "account_locked" for session in sessions)
    finally:
        db.close()

    audit = _audit_rows(factory)[-1]
    assert audit.action == "user.lock"
    assert audit.target_user_id == ids["user_b"]
    assert "revoked_sessions" in (audit.details or "")
    assert "password" not in (audit.details or "").lower()
    assert "token" not in (audit.details or "").lower()

    # Đăng nhập lại bị từ chối khi đang khóa.
    login = client.post("/api/auth/login", data={"username": "user_b", "password": PWD})
    assert login.status_code == 401


def test_admin_unlock_user_allows_login_again(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    locked = client.post(
        f"/api/admin/users/{ids['user_b']}/lock", json={}, headers=headers
    )
    assert locked.status_code == 200

    unlocked = client.post(
        f"/api/admin/users/{ids['user_b']}/unlock", json={}, headers=headers
    )
    assert unlocked.status_code == 200, unlocked.text
    assert unlocked.json()["user"]["is_active"] is True
    assert unlocked.json()["action"] == "user.unlock"

    login = client.post("/api/auth/login", data={"username": "user_b", "password": PWD})
    assert login.status_code == 200, login.text

    # Khóa tài khoản đã bị khóa từ trước ⇒ idempotent (không lỗi, không thu hồi thêm).
    again = client.post(
        f"/api/admin/users/{ids['user_c']}/lock", json={}, headers=headers
    )
    assert again.status_code == 200
    assert again.json()["changed"] is False
    assert again.json()["revoked_sessions"] == 0


def test_admin_cannot_lock_own_account(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    response = client.post(
        f"/api/admin/users/{ids['admin_a']}/lock", json={}, headers=headers
    )
    assert response.status_code == 400
    assert "tự khóa" in response.json()["detail"]

    db = factory()
    try:
        assert db.get(User, ids["admin_a"]).is_active is True
    finally:
        db.close()


def test_service_blocks_locking_last_active_admin(api_client):
    """Bảo vệ quản trị viên đang hoạt động cuối cùng (kiểm tra ở tầng service)."""
    _client, factory = api_client
    ids = _seed_users(factory)
    db = factory()
    try:
        only_admin = db.get(User, ids["admin_a"])
        fake_actor = SimpleNamespace(id=999_999, username="other_admin", role="admin")

        with pytest.raises(AdminActionError) as excinfo:
            set_admin_user_active(db, admin=fake_actor, user_id=ids["admin_a"], active=False)
        assert excinfo.value.status_code == 400
        assert "cuối cùng" in excinfo.value.detail
        db.rollback()
        assert db.get(User, ids["admin_a"]).is_active is True

        # Có 2 admin đang hoạt động ⇒ được phép khóa 1 người khác.
        second_id = _insert_user(factory, "admin_second", role="admin")
        result = set_admin_user_active(
            db, admin=fake_actor, user_id=second_id, active=False
        )
        assert result["user"]["is_active"] is False
        assert result["changed"] is True
    finally:
        db.close()


def test_admin_cannot_hard_delete_users(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    assert (
        client.delete(f"/api/admin/users/{ids['user_b']}", headers=headers).status_code
        == 405
    )
    db = factory()
    try:
        assert db.get(User, ids["user_b"]) is not None
    finally:
        db.close()


# ------------------------------------------------------------ phiên đăng nhập
def _seed_sessions_for_user_b(factory, user_id: int) -> dict[str, int]:
    """Tạo 3 phiên cho user_b: 1 active, 1 revoked, 1 expired (+ history)."""
    from app.models.models import UserSessionTokenHistory

    db = factory()
    try:
        now = datetime.utcnow()
        rows = {
            "active": UserSession(
                user_id=user_id,
                refresh_token_hash=hash_refresh_token("raw-active-token"),
                previous_token_hash=None,
                token_family_id="fam-active",
                device_name="Chrome trên Windows",
                user_agent="Mozilla/5.0 Chrome/120",
                ip_address="10.0.0.5",
                last_used_at=now - timedelta(minutes=5),
                expires_at=now + timedelta(days=10),
            ),
            "revoked": UserSession(
                user_id=user_id,
                refresh_token_hash=hash_refresh_token("raw-revoked-token"),
                previous_token_hash=None,
                token_family_id="fam-revoked",
                device_name="Android",
                user_agent="okhttp/4.0",
                ip_address="10.0.0.6",
                last_used_at=now - timedelta(days=2),
                expires_at=now + timedelta(days=10),
                revoked_at=now - timedelta(days=1),
                revoked_reason="logout",
            ),
            "expired": UserSession(
                user_id=user_id,
                refresh_token_hash=hash_refresh_token("raw-expired-token"),
                previous_token_hash=None,
                token_family_id="fam-expired",
                device_name=None,
                user_agent="Mozilla/5.0 Firefox/121",
                ip_address="10.0.0.7",
                last_used_at=now - timedelta(days=40),
                expires_at=now - timedelta(days=1),
            ),
        }
        for session in rows.values():
            db.add(session)
        db.commit()
        for session in rows.values():
            db.refresh(session)
        db.add(
            UserSessionTokenHistory(
                session_id=rows["active"].id,
                token_hash=hash_refresh_token("rotated-old-1"),
            )
        )
        db.add(
            UserSessionTokenHistory(
                session_id=rows["active"].id,
                token_hash=hash_refresh_token("rotated-old-2"),
            )
        )
        db.commit()
        return {name: int(session.id) for name, session in rows.items()}
    finally:
        db.close()


def test_admin_list_sessions_statuses_and_no_token_values(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))
    session_ids = _seed_sessions_for_user_b(factory, ids["user_b"])

    response = client.get(
        f"/api/admin/users/{ids['user_b']}/sessions?page_size=50", headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["active_sessions"] == 1
    assert body["total"] == 3

    by_id = {item["id"]: item for item in body["items"]}
    assert by_id[session_ids["active"]]["status"] == "active"
    assert by_id[session_ids["active"]]["token_rotations"] == 2
    assert by_id[session_ids["active"]]["device_name"] == "Chrome trên Windows"
    assert by_id[session_ids["revoked"]]["status"] == "revoked"
    assert by_id[session_ids["revoked"]]["revoked_reason"] == "logout"
    assert by_id[session_ids["expired"]]["status"] == "expired"
    assert by_id[session_ids["expired"]]["device_name"] == "Mozilla Firefox"
    assert all(item["is_current"] is False for item in body["items"])

    lowered = response.text.lower()
    for forbidden in ("refresh_token_hash", "token_hash", "password", "raw-active"):
        assert forbidden not in lowered

    filtered = client.get(
        f"/api/admin/users/{ids['user_b']}/sessions?status=active", headers=headers
    ).json()
    assert [item["id"] for item in filtered["items"]] == [session_ids["active"]]


def test_admin_revoke_single_and_all_sessions(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))
    session_ids = _seed_sessions_for_user_b(factory, ids["user_b"])

    single = client.post(
        f"/api/admin/users/{ids['user_b']}/sessions/{session_ids['active']}/revoke",
        json={},
        headers=headers,
    )
    assert single.status_code == 200, single.text
    assert single.json()["revoked"] is True

    again = client.post(
        f"/api/admin/users/{ids['user_b']}/sessions/{session_ids['active']}/revoke",
        json={},
        headers=headers,
    )
    assert again.status_code == 200
    assert again.json()["revoked"] is False
    assert again.json()["already_revoked"] is True

    # Phiên không thuộc người dùng này ⇒ 404.
    wrong_owner = client.post(
        f"/api/admin/users/{ids['user_c']}/sessions/{session_ids['active']}/revoke",
        json={},
        headers=headers,
    )
    assert wrong_owner.status_code == 404

    revoke_all = client.post(
        f"/api/admin/users/{ids['user_b']}/sessions/revoke-all", json={}, headers=headers
    )
    assert revoke_all.status_code == 200, revoke_all.text
    # Phiên expired (chưa bị thu hồi) cũng được đóng lại ⇒ 1 phiên bị tác động.
    assert revoke_all.json()["revoked_sessions"] == 1

    listing = client.get(
        f"/api/admin/users/{ids['user_b']}/sessions", headers=headers
    ).json()
    assert listing["active_sessions"] == 0
    assert all(item["status"] == "revoked" for item in listing["items"])

    actions = [row.action for row in _audit_rows(factory)]
    assert "session.revoke" in actions
    assert "session.revoke_all" in actions
    for row in _audit_rows(factory):
        lowered = (row.details or "").lower()
        assert "password" not in lowered
        assert "token_hash" not in lowered


def test_admin_revoke_all_sessions_counts_only_active(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))
    _create_sessions_for(factory, "user_b", 2)

    revoke_all = client.post(
        f"/api/admin/users/{ids['user_b']}/sessions/revoke-all", json={}, headers=headers
    )
    assert revoke_all.status_code == 200
    assert revoke_all.json()["revoked_sessions"] == 2
    assert "session.revoke_all" in [row.action for row in _audit_rows(factory)]


# ------------------------------------------------------------ nhật ký quản trị
def test_admin_audit_logs_endpoint_filters_and_hides_secrets(api_client):
    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    # Tạo vài hoạt động để có nhật ký.
    client.patch(
        f"/api/admin/users/{ids['user_b']}",
        json={"full_name": "Tên Mới"},
        headers=headers,
    )
    client.post(f"/api/admin/users/{ids['user_b']}/lock", json={}, headers=headers)
    client.post(f"/api/admin/users/{ids['user_b']}/unlock", json={}, headers=headers)

    response = client.get(
        f"/api/admin/audit-logs?target_user_id={ids['user_b']}", headers=headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["available"] is True
    actions = [item["action"] for item in body["items"]]
    assert actions[:3] == ["user.unlock", "user.lock", "user.update"]
    for item in body["items"]:
        assert item["admin_username"] == "admin_a"
        assert item["target_username"] == "user_b"
        assert item["created_at"]

    lowered = response.text.lower()
    for forbidden in ("password", "secret", "refresh_token", "jwt"):
        assert forbidden not in lowered

    filtered = client.get(
        "/api/admin/audit-logs?action=user.lock", headers=headers
    ).json()
    assert [item["action"] for item in filtered["items"]] == ["user.lock"]

    invalid = client.get("/api/admin/audit-logs?action=drop.table", headers=headers)
    assert invalid.status_code == 422


def test_audit_metadata_sanitizer_drops_sensitive_keys_and_truncates():
    from app.services.admin_audit import sanitize_audit_metadata, serialize_audit_details

    raw = {
        "password": "P@ssw0rd!",
        "refresh_token": "raw-refresh",
        "access_token": "raw-access",
        "password_hash": "$argon2id$...",
        "nested": {
            "Authorization": "Bearer abc",
            "cookie": "sm_admin_refresh=...",
            "keep": "ok",
        },
        "list": [{"secret": "x", "value": 1}],
        "long": "x" * 500,
    }
    cleaned = sanitize_audit_metadata(raw)
    assert "password" not in cleaned
    assert "refresh_token" not in cleaned
    assert "access_token" not in cleaned
    assert "password_hash" not in cleaned
    assert cleaned["nested"] == {"keep": "ok"}
    assert cleaned["list"] == [{"value": 1}]
    assert len(cleaned["long"]) <= 200

    serialized = serialize_audit_details({"token": "abc", "ok": 1}) or ""
    assert "abc" not in serialized
    assert '"ok":1' in serialized
    assert serialize_audit_details(None) is None


def test_audit_required_rolls_back_when_audit_table_missing(api_client):
    """ADMIN03 / TASK 00 — audit bắt buộc: thiếu bảng nhật ký ⇒ thao tác PHẢI thất bại.

    Hành vi fail-safe cũ (thao tác vẫn thành công dù không ghi được nhật ký) đã
    được thay bằng: audit + nghiệp vụ cùng transaction, audit lỗi ⇒ rollback.
    """
    from app.services.admin_audit import AuditLogError, record_admin_audit

    client, factory = api_client
    ids = _seed_users(factory)
    headers = _auth(_token_for(factory, "admin_a"))

    db = factory()
    try:
        db.execute(text("DROP TABLE admin_audit_logs"))
        db.commit()
        admin = db.get(User, ids["admin_a"])
        target = db.get(User, ids["user_b"])
        # Mặc định required=True ⇒ KHÔNG được nuốt lỗi.
        with pytest.raises(AuditLogError):
            record_admin_audit(
                db,
                admin=admin,
                action="user.lock",
                target_user=target,
                metadata={"revoked_sessions": 1},
            )
        db.rollback()
        # Chỉ luồng không đổi dữ liệu nghiệp vụ mới được dùng fail-safe tường minh.
        assert (
            record_admin_audit(
                db,
                admin=admin,
                action="user.lock",
                target_user=target,
                metadata={"revoked_sessions": 1},
                required=False,
            )
            is False
        )
        db.rollback()
    finally:
        db.close()

    # Thao tác nghiệp vụ PHẢI thất bại (503) và KHÔNG đổi dữ liệu.
    lock = client.post(
        f"/api/admin/users/{ids['user_b']}/lock", json={}, headers=headers
    )
    assert lock.status_code == 503, lock.text
    assert "nhật ký" in lock.json()["detail"].lower()

    db = factory()
    try:
        target = db.get(User, ids["user_b"])
        assert target is not None and bool(target.is_active) is True
    finally:
        db.close()

    # Trang nhật ký (chỉ đọc) vẫn an toàn: báo bảng chưa sẵn sàng thay vì 500.
    audit_list = client.get("/api/admin/audit-logs", headers=headers)
    assert audit_list.status_code == 200
    assert audit_list.json() == {
        "items": [],
        "page": 1,
        "page_size": 20,
        "total": 0,
        "total_pages": 0,
        "available": False,
    }








