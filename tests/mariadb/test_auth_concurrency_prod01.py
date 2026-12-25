"""Kiểm thử ĐỒNG THỜI login/logout trên MariaDB thật (PRODUCTION_01 — TASK 02).

Bối cảnh: trước khi triển khai production cần xác nhận các thao tác đồng thời
(đăng nhập nhiều tab / login + logout cùng lúc / refresh + logout cùng lúc)
không gây lỗi 500, không thu hồi nhầm phiên của tab khác và không làm mất
phiên đang dùng.

Mọi thao tác chỉ trên database ``stockmate_test*`` (guard loopback đã xác minh).
"""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import text

from app.core.security import password_hash
from app.models.models import User
from app.services.session_service import (
    SessionError,
    create_session,
    revoke_session,
    rotate_refresh_token,
)

pytestmark = pytest.mark.mariadb

PASSWORD = "Passw0rd!123"


def _make_user(db, username: str) -> User:
    user = User(
        username=username,
        email=f"{username}@example.test",
        password_hash=password_hash.hash(PASSWORD),
        role="user",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _run_threads(targets: list) -> list:
    """Chạy các worker song song rồi gom kết quả (worker trả value hoặc ném lỗi)."""
    results: list = [None] * len(targets)
    lock = threading.Lock()

    def wrap(index, fn):
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001
            value = exc
        with lock:
            results[index] = value

    threads = [
        threading.Thread(target=wrap, args=(index, fn)) for index, fn in enumerate(targets)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


def test_concurrent_login_creates_independent_sessions(seed_stocks, maria_session_factory):
    """2 tab đăng nhập cùng lúc ⇒ 2 phiên độc lập, logout 1 tab không ảnh hưởng tab kia."""
    setup = maria_session_factory()
    try:
        user = _make_user(setup, "concurrent_login")
        user_id = user.id
    finally:
        setup.close()

    barrier = threading.Barrier(2)

    def login(device: str):
        def run():
            db = maria_session_factory()
            try:
                owner = db.get(User, user_id)
                barrier.wait(timeout=10)
                session, token = create_session(db, owner, device_name=device)
                return session.id, token
            finally:
                db.close()

        return run

    results = _run_threads([login("tab-a"), login("tab-b")])
    assert all(isinstance(item, tuple) for item in results), results
    session_ids = {item[0] for item in results}
    assert len(session_ids) == 2, results

    # Logout tab A chỉ thu hồi phiên A; phiên B vẫn rotate được bình thường.
    db = maria_session_factory()
    try:
        session_a, token_a = results[0]
        session_b, token_b = results[1]
        assert revoke_session(db, session_a, reason="logout") is True

        rows = {
            row["id"]: row["revoked_reason"]
            for row in db.execute(
                text("SELECT id, revoked_reason FROM user_sessions")
            ).mappings()
        }
        assert rows[session_a] == "logout"
        assert rows[session_b] is None

        rotated, new_token = rotate_refresh_token(db, token_b)
        assert rotated.id == session_b and new_token != token_b
        with pytest.raises(SessionError):
            rotate_refresh_token(db, token_a)
    finally:
        db.close()


def test_concurrent_logout_same_session_is_idempotent(seed_stocks, maria_session_factory):
    """2 tab cùng gọi logout cho CÙNG phiên ⇒ không crash, phiên bị thu hồi đúng 1 lần."""
    db = maria_session_factory()
    try:
        user = _make_user(db, "concurrent_logout")
        session, _token = create_session(db, user, device_name="tab-a")
        session_id = session.id
        user_id = user.id
    finally:
        db.close()

    barrier = threading.Barrier(2)

    def logout():
        def run():
            worker_db = maria_session_factory()
            try:
                barrier.wait(timeout=10)
                return revoke_session(worker_db, session_id, reason="logout")
            finally:
                worker_db.close()

        return run

    results = _run_threads([logout(), logout()])
    assert all(isinstance(item, bool) for item in results), results
    # Idempotent: tối đa 1 worker thấy "có thay đổi", worker kia trả False (không lỗi).
    assert results.count(True) == 1, results

    check = maria_session_factory()
    try:
        row = check.execute(
            text(
                "SELECT revoked_at, revoked_reason FROM user_sessions "
                "WHERE id = :sid AND user_id = :uid"
            ),
            {"sid": session_id, "uid": user_id},
        ).mappings().one()
        assert row["revoked_at"] is not None
        assert row["revoked_reason"] == "logout"
    finally:
        check.close()


def test_concurrent_login_and_logout_do_not_cross_revoke(seed_stocks, maria_session_factory):
    """Đồng thời: tab A logout phiên A, tab B đăng nhập phiên mới ⇒ không thu hồi nhầm."""
    setup = maria_session_factory()
    try:
        user_a = _make_user(setup, "concurrent_mix_a")
        user_b = _make_user(setup, "concurrent_mix_b")
        existing, _existing_token = create_session(setup, user_a, device_name="tab-a")
        existing_id = existing.id
        user_a_id = user_a.id
        user_b_id = user_b.id
    finally:
        setup.close()

    barrier = threading.Barrier(2)

    def logout_existing():
        def run():
            db = maria_session_factory()
            try:
                barrier.wait(timeout=10)
                return revoke_session(db, existing_id, reason="logout")
            finally:
                db.close()

        return run

    def login_new():
        def run():
            db = maria_session_factory()
            try:
                owner = db.get(User, user_b_id)
                barrier.wait(timeout=10)
                session, token = create_session(db, owner, device_name="tab-b")
                return session.id, token
            finally:
                db.close()

        return run

    results = _run_threads([logout_existing(), login_new()])
    assert results[0] is True, results
    assert isinstance(results[1], tuple), results
    new_session_id, new_token = results[1]
    assert new_session_id != existing_id

    db = maria_session_factory()
    try:
        rows = {
            row["id"]: (row["user_id"], row["revoked_reason"])
            for row in db.execute(
                text("SELECT id, user_id, revoked_reason FROM user_sessions")
            ).mappings()
        }
        assert rows[existing_id] == (user_a_id, "logout")
        assert rows[new_session_id] == (user_b_id, None)

        rotated, _token = rotate_refresh_token(db, new_token)
        assert rotated.id == new_session_id
    finally:
        db.close()


def test_concurrent_refresh_and_logout_never_crash(seed_stocks, maria_session_factory):
    """Refresh và logout chạy đồng thời trên cùng phiên ⇒ không crash, phiên kết thúc bị thu hồi."""
    db = maria_session_factory()
    try:
        user = _make_user(db, "concurrent_race")
        session, token = create_session(db, user, device_name="tab-race")
        session_id = session.id
    finally:
        db.close()

    barrier = threading.Barrier(2)

    def refresh():
        def run():
            worker_db = maria_session_factory()
            try:
                barrier.wait(timeout=10)
                _s, new_token = rotate_refresh_token(worker_db, token)
                return ("ok", new_token)
            except SessionError as exc:
                return ("error", type(exc).__name__)
            finally:
                worker_db.close()

        return run

    def logout():
        def run():
            worker_db = maria_session_factory()
            try:
                barrier.wait(timeout=10)
                return ("logout", revoke_session(worker_db, session_id, reason="logout"))
            finally:
                worker_db.close()

        return run

    results = _run_threads([refresh(), logout()])
    for item in results:
        assert not isinstance(item, Exception), results
    refresh_outcome = results[0]
    assert refresh_outcome[0] in {"ok", "error"}, results
    if refresh_outcome[0] == "error":
        assert refresh_outcome[1] in {
            "SessionRevokedError",
            "SessionExpiredError",
            "SessionReuseDetectedError",
            "SessionInvalidError",
        }, results

    # Dù thứ tự thế nào, sau khi cả hai xong thì phiên PHẢI bị thu hồi.
    check = maria_session_factory()
    try:
        row = check.execute(
            text("SELECT revoked_at, revoked_reason FROM user_sessions WHERE id = :sid"),
            {"sid": session_id},
        ).mappings().one()
        assert row["revoked_at"] is not None
        assert row["revoked_reason"] in {"logout", "reuse_detected"}
    finally:
        check.close()

