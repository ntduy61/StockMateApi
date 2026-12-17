"""Unit test cho session & refresh-token rotation (Phase 02B — Task 03)."""

from __future__ import annotations

from datetime import timedelta

import pytest

import db_factory
from app.core.security import password_hash
from app.models.models import User
from app.services import session_service as ss


@pytest.fixture()
def db():
    engine = db_factory.create_sqlite_engine()
    factory = db_factory.create_session_factory(engine)
    session = factory()
    user = User(
        username="sessuser",
        email="sess@example.com",
        password_hash=password_hash.hash("Secret123!"),
        full_name="Sess",
        role="user",
        is_active=True,
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    try:
        yield session, user
    finally:
        session.close()


def test_create_session_stores_hash_not_plaintext(db):
    session, user = db
    record, raw = ss.create_session(session, user)

    assert raw
    assert record.refresh_token_hash == ss.hash_refresh_token(raw)
    assert record.refresh_token_hash != raw
    # Không lưu plaintext ở bất kỳ cột nào.
    assert raw not in (record.previous_token_hash or "")


def test_get_active_session(db):
    session, user = db
    record, _ = ss.create_session(session, user)
    assert ss.get_active_session(session, record.id) is not None

    ss.revoke_session(session, record.id)
    assert ss.get_active_session(session, record.id) is None


def test_rotate_refresh_token_changes_hash(db):
    session, user = db
    record, raw1 = ss.create_session(session, user)

    rotated, raw2 = ss.rotate_refresh_token(session, raw1)

    assert raw2 != raw1
    assert rotated.id == record.id
    assert rotated.refresh_token_hash == ss.hash_refresh_token(raw2)
    assert rotated.previous_token_hash == ss.hash_refresh_token(raw1)


def test_reuse_old_refresh_token_revokes_session(db):
    session, user = db
    record, raw1 = ss.create_session(session, user)
    ss.rotate_refresh_token(session, raw1)

    # Trình lại token cũ ⇒ reuse.
    with pytest.raises(ss.SessionReuseDetectedError):
        ss.rotate_refresh_token(session, raw1)

    assert ss.get_active_session(session, record.id) is None


def test_concurrent_rotation_only_one_wins(db):
    """Mô phỏng 2 request đồng thời dùng cùng refresh token."""
    session, user = db
    _record, raw1 = ss.create_session(session, user)

    # Request 1 thắng.
    ss.rotate_refresh_token(session, raw1)

    # Request 2 (dùng cùng token) thất bại — không thể rotate 2 lần.
    with pytest.raises(ss.SessionError):
        ss.rotate_refresh_token(session, raw1)


def test_rotate_expired_session_raises(db):
    session, user = db
    _record, raw = ss.create_session(
        session, user, expires_at=ss.utcnow_naive() - timedelta(seconds=1)
    )
    with pytest.raises(ss.SessionExpiredError):
        ss.rotate_refresh_token(session, raw)


def test_revoke_all_sessions_except_current(db):
    session, user = db
    first, _ = ss.create_session(session, user)
    second, _ = ss.create_session(session, user)
    third, _ = ss.create_session(session, user)

    count = ss.revoke_all_sessions(session, user.id, except_session_id=second.id)
    assert count == 2

    assert ss.get_active_session(session, first.id) is None
    assert ss.get_active_session(session, second.id) is not None
    assert ss.get_active_session(session, third.id) is None


def test_revoke_by_refresh_token(db):
    session, user = db
    record, raw = ss.create_session(session, user)
    assert ss.revoke_by_refresh_token(session, raw) is True
    assert ss.get_active_session(session, record.id) is None
    # Idempotent.
    assert ss.revoke_by_refresh_token(session, raw) is False


def test_list_active_sessions(db):
    session, user = db
    first, _ = ss.create_session(session, user)
    second, _ = ss.create_session(session, user)
    ss.revoke_session(session, first.id)

    active = ss.list_active_sessions(session, user.id)
    assert [s.id for s in active] == [second.id]
