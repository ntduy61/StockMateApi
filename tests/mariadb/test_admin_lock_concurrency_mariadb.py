"""Đồng thời khóa 2 admin khác nhau trên MariaDB thật (ADMIN03 / TASK 00).

Kịch bản race: hệ thống còn đúng 2 admin đang hoạt động (A, B). A khóa B và B
khóa A **cùng lúc**.

- Trước khi siết (ADMIN02): cả 2 request đều đọc ``COUNT(admin active) = 2``
  bằng truy vấn thường ⇒ cả 2 cùng commit ⇒ **0 admin hoạt động** (mất quyền
  quản trị toàn hệ thống).
- Sau khi siết (ADMIN03): thao tác đọc danh sách admin bằng
  ``SELECT ... FOR UPDATE`` ⇒ 2 transaction bị tuần tự hoá; request sau (sau khi
  chờ khoá) đọc được trạng thái đã commit ⇒ chỉ 1 request thành công, 1 request
  nhận lỗi 400 ⇒ luôn còn 1 admin hoạt động.

Test tắt mutex trong process để buộc race xảy ra ở tầng database (đúng điều
cần bảo vệ khi chạy nhiều worker/process).
"""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import func, select

from app.models.models import AdminAuditLog, User
from app.services import admin_users
from app.services.admin_users import AdminActionError, set_admin_user_active

pytestmark = pytest.mark.mariadb

#: Chạy lặp nhiều lần để bắt được race (deterministic về kết quả cuối cùng).
ROUNDS = 5


class _NoLock:
    """Thay mutex process bằng no-op để buộc tranh chấp ở tầng DB."""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _seed_two_admins(engine) -> tuple[int, int]:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash, full_name, role, is_active) "
            "VALUES ('race_admin_a', 'race_admin_a@example.test', 'x', 'Admin A', 'admin', 1), "
            "('race_admin_b', 'race_admin_b@example.test', 'x', 'Admin B', 'admin', 1)"
        )
        rows = conn.exec_driver_sql(
            "SELECT id, username FROM users WHERE username IN ('race_admin_a', 'race_admin_b') "
            "ORDER BY id"
        ).fetchall()
    assert len(rows) == 2
    return int(rows[0][0]), int(rows[1][0])


def _reset_round(engine, admin_ids: tuple[int, int]) -> None:
    id_list = ", ".join(str(value) for value in admin_ids)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"UPDATE users SET is_active = 1 WHERE id IN ({id_list})")
        conn.exec_driver_sql("DELETE FROM admin_audit_logs")


def _active_admin_count(engine) -> int:
    with engine.connect() as conn:
        return int(
            conn.exec_driver_sql(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
            ).scalar()
            or 0
        )


def test_concurrent_lock_of_last_two_admins_keeps_one_active(
    clean_db, maria_engine, maria_session_factory, monkeypatch
):
    admin_a_id, admin_b_id = _seed_two_admins(maria_engine)
    # Buộc race ở tầng DB (không bị mutex trong process che mất).
    monkeypatch.setattr(admin_users, "_ADMIN_STATUS_GUARD", _NoLock())

    for round_index in range(ROUNDS):
        _reset_round(maria_engine, (admin_a_id, admin_b_id))
        barrier = threading.Barrier(2)
        outcomes: list[dict] = []
        outcome_lock = threading.Lock()

        def lock_target(actor_id: int, target_id: int) -> None:
            db = maria_session_factory()
            try:
                actor = db.get(User, actor_id)
                assert actor is not None
                barrier.wait(timeout=10)
                try:
                    result = set_admin_user_active(
                        db, admin=actor, user_id=target_id, active=False
                    )
                    with outcome_lock:
                        outcomes.append({"ok": True, "result": result})
                except AdminActionError as exc:
                    db.rollback()
                    with outcome_lock:
                        outcomes.append(
                            {"ok": False, "status": exc.status_code, "detail": exc.detail}
                        )
            finally:
                db.close()

        threads = [
            threading.Thread(target=lock_target, args=(admin_a_id, admin_b_id)),
            threading.Thread(target=lock_target, args=(admin_b_id, admin_a_id)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive(), "thread khóa bị treo (deadlock?)"

        successes = [item for item in outcomes if item["ok"]]
        failures = [item for item in outcomes if not item["ok"]]
        assert len(outcomes) == 2, outcomes
        assert len(successes) <= 1, (
            f"vòng {round_index}: cả 2 yêu cầu khóa đều thành công ⇒ mất hết admin"
        )
        assert _active_admin_count(maria_engine) >= 1, (
            f"vòng {round_index}: không còn admin đang hoạt động"
        )
        if failures:
            assert failures[0]["status"] == 400, failures
            assert "cuối cùng" in failures[0]["detail"]

        db = maria_session_factory()
        try:
            audit_count = int(db.scalar(select(func.count(AdminAuditLog.id))) or 0)
            assert audit_count == len(successes), (
                "audit phải ghi đúng số thao tác thành công (cùng transaction)"
            )
            states = {int(user.id): bool(user.is_active) for user in db.scalars(select(User)).all()}
            assert sorted(states.values()) == [False, True], states
        finally:
            db.close()


def test_concurrent_lock_of_two_normal_users_both_succeed(
    clean_db, maria_engine, maria_session_factory, monkeypatch
):
    """Khóa 2 tài khoản thường đồng thời ⇒ cả 2 thành công, admin không bị ảnh hưởng."""
    admin_a_id, admin_b_id = _seed_two_admins(maria_engine)
    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash, full_name, role, is_active) "
            "VALUES ('race_user_c', 'race_user_c@example.test', 'x', 'User C', 'user', 1), "
            "('race_user_d', 'race_user_d@example.test', 'x', 'User D', 'user', 1)"
        )
        user_ids = [
            int(row[0])
            for row in conn.exec_driver_sql(
                "SELECT id FROM users WHERE username IN ('race_user_c', 'race_user_d') "
                "ORDER BY id"
            ).fetchall()
        ]
    assert len(user_ids) == 2
    monkeypatch.setattr(admin_users, "_ADMIN_STATUS_GUARD", _NoLock())

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def lock_user(actor_id: int, target_id: int) -> None:
        db = maria_session_factory()
        try:
            actor = db.get(User, actor_id)
            assert actor is not None
            barrier.wait(timeout=10)
            set_admin_user_active(db, admin=actor, user_id=target_id, active=False)
        except BaseException as exc:  # noqa: BLE001 — thu lại để assert ở thread chính
            errors.append(exc)
        finally:
            db.close()

    threads = [
        threading.Thread(target=lock_user, args=(admin_a_id, user_ids[0])),
        threading.Thread(target=lock_user, args=(admin_b_id, user_ids[1])),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert errors == []
    assert _active_admin_count(maria_engine) == 2
    db = maria_session_factory()
    try:
        states = {int(user.id): bool(user.is_active) for user in db.scalars(select(User)).all()}
        assert states[user_ids[0]] is False
        assert states[user_ids[1]] is False
        assert states[admin_a_id] is True
        assert states[admin_b_id] is True
        audit_count = int(db.scalar(select(func.count(AdminAuditLog.id))) or 0)
        assert audit_count == 2
    finally:
        db.close()
