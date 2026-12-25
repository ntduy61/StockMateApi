"""Hồi quy bảo mật ADMIN03 / TASK 00 (offline — SQLite in-memory).

Hai yêu cầu được khoá bằng test:

1. **Bảo vệ admin cuối cùng khi nhiều thao tác khóa đồng thời**
   - Danh sách admin đang hoạt động được đọc bằng ``SELECT ... FOR UPDATE``
     (MariaDB/InnoDB) theo thứ tự ``users.id`` ⇒ 2 request đồng thời bị tuần tự
     hoá, request sau đọc trạng thái đã commit (không dùng ảnh chụp cũ).
   - Quyết định "admin cuối cùng" dựa trên **kết quả đọc có khoá**, không dựa
     trên ``COUNT(*)`` thường hay identity map (test mô phỏng race).
   - Có test đồng thời thật trên MariaDB:
     ``tests/mariadb/test_admin_lock_concurrency_mariadb.py``.
2. **Thay đổi dữ liệu + audit cùng transaction; audit bắt buộc lỗi ⇒ thất bại**
   - Audit lỗi ⇒ HTTP 503, rollback toàn bộ (tài khoản vẫn hoạt động, họ tên
     không đổi, phiên không bị thu hồi, không có bản ghi audit dở dang).
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import mysql

from app.core.security import create_access_token, password_hash
from app.models.models import AdminAuditLog, User, UserSession
from app.services import admin_users
from app.services.admin_audit import (
    ACTION_STOCK_ACTIVATE,
    ACTION_STOCK_DEACTIVATE,
    ACTION_STOCK_UPDATE,
    AUDIT_ACTIONS,
    AuditLogError,
    record_admin_audit,
)
from app.services.admin_users import AdminActionError, set_admin_user_active
from app.services.session_service import create_session

PWD = "UserSecret123!"


def _insert_user(factory, username: str, *, role: str = "user", is_active: bool = True) -> int:
    db = factory()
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


def _token_for(factory, username: str) -> str:
    db = factory()
    try:
        user = db.scalar(select(User).where(User.username == username))
        assert user is not None
        session, _raw = create_session(
            db, user, device_name="Test Device", user_agent="pytest", ip_address="127.0.0.1"
        )
        return create_access_token(user, session_id=int(session.id))
    finally:
        db.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _audit_rows(factory) -> list[AdminAuditLog]:
    db = factory()
    try:
        return list(db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id)).all())
    finally:
        db.close()


def _active_sessions(factory, user_id: int) -> list[UserSession]:
    db = factory()
    try:
        return list(
            db.scalars(
                select(UserSession).where(
                    UserSession.user_id == user_id,
                    UserSession.revoked_at.is_(None),
                )
            ).all()
        )
    finally:
        db.close()


# ----------------------------------------------------------- khoá dòng admin
def test_active_admin_lock_statement_uses_for_update_and_stable_order():
    """Câu khoá phải là ``SELECT ... FOR UPDATE`` + ``ORDER BY users.id`` (chống deadlock).

    WHERE chỉ lọc ``role = 'admin'`` (KHÔNG lọc ``is_active``) để tránh lỗi
    MariaDB 1020 khi bản cập nhật mới nhất của dòng không còn thoả điều kiện.
    """
    stmt = admin_users._locked_admin_accounts_stmt().with_for_update()
    sql = " ".join(str(stmt.compile(dialect=mysql.dialect())).split())
    assert sql.endswith("ORDER BY users.id FOR UPDATE"), sql
    assert "users.`role`" in sql
    assert "is_active" in sql  # có trong SELECT (đọc trạng thái mới nhất)
    assert "users.is_active IS true" not in sql  # nhưng KHÔNG lọc trong WHERE


def test_mutex_guard_exists_for_single_process_serialization():
    """Mutex trong process là lớp bảo vệ thứ hai (uvicorn 1 worker)."""
    assert hasattr(admin_users, "_ADMIN_STATUS_GUARD")
    assert hasattr(admin_users._ADMIN_STATUS_GUARD, "acquire")


def test_last_admin_guard_uses_locked_read_not_stale_snapshot(api_client, monkeypatch):
    """Mô phỏng race: sau khi chờ khoá chỉ còn 1 admin hoạt động ⇒ phải từ chối.

    Identity map của session vẫn thấy ``target.is_active = True`` (bản đọc cũ),
    nhưng quyết định phải dựa trên danh sách admin đọc có khoá (chỉ còn actor).
    """
    _client, factory = api_client
    actor_id = _insert_user(factory, "race_actor", role="admin")
    target_id = _insert_user(factory, "race_target", role="admin")

    monkeypatch.setattr(admin_users, "_lock_active_admin_ids", lambda _db: [actor_id])

    db = factory()
    try:
        actor = db.get(User, actor_id)
        target = db.get(User, target_id)
        assert target.is_active is True  # bản đọc cũ trong session

        with pytest.raises(AdminActionError) as excinfo:
            set_admin_user_active(db, admin=actor, user_id=target_id, active=False)
        assert excinfo.value.status_code == 400
        assert "cuối cùng" in excinfo.value.detail
        db.rollback()
    finally:
        db.close()

    db = factory()
    try:
        assert db.get(User, target_id).is_active is True
    finally:
        db.close()


def test_lock_allowed_when_locked_read_reports_two_active_admins(api_client, monkeypatch):
    """Khi đọc có khoá thấy ≥ 2 admin hoạt động ⇒ cho phép khoá 1 người."""
    _client, factory = api_client
    actor_id = _insert_user(factory, "two_actor", role="admin")
    target_id = _insert_user(factory, "two_target", role="admin")

    monkeypatch.setattr(
        admin_users, "_lock_active_admin_ids", lambda _db: [actor_id, target_id]
    )

    db = factory()
    try:
        actor = db.get(User, actor_id)
        result = set_admin_user_active(db, admin=actor, user_id=target_id, active=False)
        assert result["changed"] is True
        assert result["user"]["is_active"] is False
    finally:
        db.close()

    rows = _audit_rows(factory)
    assert [row.action for row in rows] == ["user.lock"]
    assert rows[0].target_username == "two_target"


def test_lock_uses_freshly_locked_target_row(api_client, monkeypatch):
    """``_load_user_for_update`` phải được gọi trước khi quyết định (populate_existing)."""
    _client, factory = api_client
    actor_id = _insert_user(factory, "fresh_actor", role="admin")
    target_id = _insert_user(factory, "fresh_target", role="admin")

    calls: list[tuple[str, int | None]] = []
    real_admins = admin_users._lock_active_admin_ids
    real_target = admin_users._load_user_for_update

    def spy_admins(db):
        ids = real_admins(db)
        calls.append(("admins", len(ids)))
        return ids

    def spy_target(db, user_id):
        calls.append(("target", int(user_id)))
        return real_target(db, user_id)

    monkeypatch.setattr(admin_users, "_lock_active_admin_ids", spy_admins)
    monkeypatch.setattr(admin_users, "_load_user_for_update", spy_target)

    db = factory()
    try:
        actor = db.get(User, actor_id)
        set_admin_user_active(db, admin=actor, user_id=target_id, active=False)
    finally:
        db.close()

    assert calls[0] == ("admins", 2)
    assert calls[1] == ("target", target_id)


# ------------------------------------------- audit cùng transaction (TASK 00)
def _raise_audit_error(*_args, **_kwargs):
    raise AuditLogError("audit bắt buộc thất bại (test)")


def test_lock_user_rolls_back_when_audit_fails(api_client, monkeypatch):
    client, factory = api_client
    _insert_user(factory, "audit_admin_a", role="admin")
    target_id = _insert_user(factory, "audit_target_a", role="user")
    db = factory()
    try:
        target = db.get(User, target_id)
        create_session(
            db, target, device_name="Phone", user_agent="okhttp", ip_address="1.1.1.1"
        )
    finally:
        db.close()
    assert len(_active_sessions(factory, target_id)) == 1

    headers = _auth(_token_for(factory, "audit_admin_a"))
    monkeypatch.setattr(admin_users, "record_admin_audit", _raise_audit_error)

    response = client.post(
        f"/api/admin/users/{target_id}/lock", json={}, headers=headers
    )
    assert response.status_code == 503, response.text
    assert "nhật ký" in response.json()["detail"].lower()

    db = factory()
    try:
        assert db.get(User, target_id).is_active is True
    finally:
        db.close()
    # Phiên KHÔNG bị thu hồi (rollback toàn bộ transaction).
    assert len(_active_sessions(factory, target_id)) == 1
    assert _audit_rows(factory) == []


def test_update_user_rolls_back_when_audit_fails(api_client, monkeypatch):
    client, factory = api_client
    _insert_user(factory, "audit_admin_b", role="admin")
    target_id = _insert_user(factory, "audit_target_b", role="user")
    headers = _auth(_token_for(factory, "audit_admin_b"))

    monkeypatch.setattr(admin_users, "record_admin_audit", _raise_audit_error)
    response = client.patch(
        f"/api/admin/users/{target_id}",
        json={"full_name": "Tên Không Được Lưu"},
        headers=headers,
    )
    assert response.status_code == 503, response.text

    db = factory()
    try:
        assert db.get(User, target_id).full_name == "Audit_Target_B Name"
    finally:
        db.close()
    assert _audit_rows(factory) == []


def test_revoke_session_rolls_back_when_audit_fails(api_client, monkeypatch):
    client, factory = api_client
    _insert_user(factory, "audit_admin_c", role="admin")
    target_id = _insert_user(factory, "audit_target_c", role="user")
    db = factory()
    try:
        target = db.get(User, target_id)
        session, _raw = create_session(
            db, target, device_name="Tablet", user_agent="pytest", ip_address="2.2.2.2"
        )
        session_id = int(session.id)
    finally:
        db.close()
    headers = _auth(_token_for(factory, "audit_admin_c"))

    monkeypatch.setattr(admin_users, "record_admin_audit", _raise_audit_error)
    response = client.post(
        f"/api/admin/users/{target_id}/sessions/{session_id}/revoke",
        json={},
        headers=headers,
    )
    assert response.status_code == 503, response.text
    assert len(_active_sessions(factory, target_id)) == 1
    assert _audit_rows(factory) == []


def test_revoke_all_sessions_rolls_back_when_audit_fails(api_client, monkeypatch):
    client, factory = api_client
    _insert_user(factory, "audit_admin_d", role="admin")
    target_id = _insert_user(factory, "audit_target_d", role="user")
    db = factory()
    try:
        target = db.get(User, target_id)
        create_session(db, target, device_name="A", user_agent="pytest", ip_address="3.3.3.3")
        create_session(db, target, device_name="B", user_agent="pytest", ip_address="3.3.3.4")
    finally:
        db.close()
    headers = _auth(_token_for(factory, "audit_admin_d"))

    monkeypatch.setattr(admin_users, "record_admin_audit", _raise_audit_error)
    response = client.post(
        f"/api/admin/users/{target_id}/sessions/revoke-all", json={}, headers=headers
    )
    assert response.status_code == 503, response.text
    assert len(_active_sessions(factory, target_id)) == 2
    assert _audit_rows(factory) == []


def test_successful_lock_commits_business_change_and_audit_together(api_client):
    client, factory = api_client
    _insert_user(factory, "together_admin", role="admin")
    target_id = _insert_user(factory, "together_target", role="user")
    headers = _auth(_token_for(factory, "together_admin"))

    response = client.post(
        f"/api/admin/users/{target_id}/lock", json={}, headers=headers
    )
    assert response.status_code == 200, response.text

    db = factory()
    try:
        assert db.get(User, target_id).is_active is False
    finally:
        db.close()
    rows = _audit_rows(factory)
    assert len(rows) == 1
    assert rows[0].action == "user.lock"
    assert rows[0].target_username == "together_target"
    assert rows[0].admin_username == "together_admin"


def test_stock_audit_actions_are_valid_filters(api_client):
    """ADMIN03: hành động audit của cổ phiếu phải nằm trong allowlist lọc."""
    for action in (ACTION_STOCK_UPDATE, ACTION_STOCK_ACTIVATE, ACTION_STOCK_DEACTIVATE):
        assert action in AUDIT_ACTIONS

    client, factory = api_client
    _insert_user(factory, "audit_filter_admin", role="admin")
    headers = _auth(_token_for(factory, "audit_filter_admin"))
    response = client.get(
        f"/api/admin/audit-logs?action={ACTION_STOCK_UPDATE}", headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []

    invalid = client.get("/api/admin/audit-logs?action=stock.drop", headers=headers)
    assert invalid.status_code == 422


def test_record_admin_audit_required_flag_behavior(api_client):
    """``required=False`` vẫn fail-safe; mặc định ``required=True`` ném lỗi."""
    from sqlalchemy import text

    _client, factory = api_client
    admin_id = _insert_user(factory, "flag_admin", role="admin")
    target_id = _insert_user(factory, "flag_target", role="user")
    db = factory()
    try:
        db.execute(text("DROP TABLE admin_audit_logs"))
        db.commit()
        admin = db.get(User, admin_id)
        target = db.get(User, target_id)
        assert (
            record_admin_audit(
                db, admin=admin, action="user.lock", target_user=target, required=False
            )
            is False
        )
        with pytest.raises(AuditLogError):
            record_admin_audit(db, admin=admin, action="user.lock", target_user=target)
        db.rollback()
    finally:
        db.close()
