"""Kiểm thử auth/session trên MariaDB thật (Phase 02C — Task 05).

Bao gồm:
- Reuse detection **nhiều vòng** (A → B → C rồi dùng lại A / B) + commit trạng thái thu hồi.
- Concurrent refresh (2 thread, 2 connection riêng) trên MariaDB (SELECT ... FOR UPDATE).
- Cleanup phiên hết hạn + lịch sử token cũ.
- Sliding expiration có/không bật (mặc định giữ hành vi 02B).
- Token legacy (không ``sid``) bị chặn khi đặt ``LEGACY_TOKEN_CUTOFF``.
"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.core.config import get_settings
from app.core.security import create_access_token, password_hash
from app.models.models import User
from app.services.session_service import (
    SessionError,
    SessionReuseDetectedError,
    SessionRevokedError,
    cleanup_expired_sessions,
    create_session,
    hash_refresh_token,
    rotate_refresh_token,
    utcnow_naive,
)

pytestmark = pytest.mark.mariadb

PASSWORD = "Passw0rd!123"


def _make_user(db, username: str = "session_user") -> User:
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


@pytest.fixture()
def session_context(seed_stocks, maria_session_factory):
    db = maria_session_factory()
    user = _make_user(db)
    session, raw = create_session(db, user)
    yield db, maria_session_factory, user, session, raw
    db.close()


def test_reuse_of_token_older_than_one_rotation_is_detected(session_context):
    db, _factory, _user, _session, token_a = session_context

    _s, token_b = rotate_refresh_token(db, token_a)
    _s2, token_c = rotate_refresh_token(db, token_b)

    with pytest.raises(SessionReuseDetectedError):
        rotate_refresh_token(db, token_a)

    db.expire_all()
    row = db.execute(
        text("SELECT revoked_at, revoked_reason FROM user_sessions")
    ).mappings().first()
    assert row["revoked_at"] is not None
    assert row["revoked_reason"] == "reuse_detected"

    # Token mới nhất cũng không dùng được nữa (cả họ bị thu hồi).
    with pytest.raises(SessionRevokedError):
        rotate_refresh_token(db, token_c)

    # Lịch sử chỉ lưu hash, không lưu plaintext.
    hashes = [
        r[0]
        for r in db.execute(text("SELECT token_hash FROM user_session_token_history")).all()
    ]
    assert hash_refresh_token(token_a) in hashes
    assert token_a not in hashes


def test_reuse_of_previous_token_is_detected(session_context):
    db, _factory, _user, _session, token_a = session_context
    _s, token_b = rotate_refresh_token(db, token_a)

    with pytest.raises(SessionReuseDetectedError):
        rotate_refresh_token(db, token_a)

    with pytest.raises(SessionRevokedError):
        rotate_refresh_token(db, token_b)


def test_token_history_is_bounded(session_context, monkeypatch):
    db, _factory, _user, _session, token = session_context
    monkeypatch.setenv("REFRESH_TOKEN_HISTORY_MAX", "3")
    get_settings.cache_clear()
    try:
        for _ in range(6):
            _s, token = rotate_refresh_token(db, token)
        count = db.execute(
            text("SELECT COUNT(*) FROM user_session_token_history")
        ).scalar()
        assert count == 3
    finally:
        monkeypatch.delenv("REFRESH_TOKEN_HISTORY_MAX", raising=False)
        get_settings.cache_clear()



def test_concurrent_refresh_only_one_succeeds(session_context):
    _db, factory, _user, _session, token = session_context
    barrier = threading.Barrier(2)
    results: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker():
        db = factory()
        try:
            barrier.wait(timeout=10)
            try:
                _s, new_token = rotate_refresh_token(db, token)
                outcome = ("ok", new_token)
            except SessionError as exc:
                outcome = ("error", type(exc).__name__)
        except Exception as exc:  # noqa: BLE001
            outcome = ("crash", type(exc).__name__)
        finally:
            db.close()
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    statuses = [status for status, _ in results]
    assert statuses.count("ok") == 1, results
    assert "crash" not in statuses, results

    check = factory()
    try:
        row = check.execute(
            text("SELECT revoked_reason FROM user_sessions")
        ).mappings().first()
        # Bên thua bị coi là reuse (strict mặc định) ⇒ thu hồi cả phiên.
        assert row["revoked_reason"] == "reuse_detected"
    finally:
        check.close()


def test_cleanup_expired_sessions_removes_only_stale_rows(session_context):
    db, _factory, _user, _session, token = session_context
    now = utcnow_naive()

    db.execute(
        text(
            "INSERT INTO user_sessions (user_id, refresh_token_hash, "
            "token_family_id, created_at, expires_at, revoked_at, revoked_reason) "
            "VALUES (1, 'stale-hash', 'stale-family', :old, :old, :old, 'logout')"
        ),
        {"old": now - timedelta(days=120)},
    )
    db.commit()

    preview = cleanup_expired_sessions(db, dry_run=True)
    assert preview["sessions_deleted"] >= 1

    deleted = cleanup_expired_sessions(db)
    assert deleted["sessions_deleted"] >= 1

    remaining = db.execute(text("SELECT COUNT(*) FROM user_sessions")).scalar()
    assert remaining == 1
    # Token hiện tại vẫn hoạt động sau cleanup.
    _s, _new = rotate_refresh_token(db, token)


def test_sliding_expiration_extends_but_never_beyond_absolute_cap(
    session_context, monkeypatch
):
    db, _factory, _user, session, token = session_context

    monkeypatch.setenv("REFRESH_TOKEN_SLIDING_ENABLED", "true")
    monkeypatch.setenv("REFRESH_TOKEN_EXPIRE_DAYS", "30")
    monkeypatch.setenv("REFRESH_TOKEN_ABSOLUTE_MAX_DAYS", "31")
    get_settings.cache_clear()
    try:
        db.execute(
            text("UPDATE user_sessions SET expires_at = :soon WHERE id = :sid"),
            {"soon": utcnow_naive() + timedelta(days=1), "sid": session.id},
        )
        db.commit()

        rotated, _new = rotate_refresh_token(db, token)
        assert rotated.expires_at > utcnow_naive() + timedelta(days=29)
        cap = rotated.created_at + timedelta(days=31)
        assert rotated.expires_at <= cap
    finally:
        monkeypatch.delenv("REFRESH_TOKEN_SLIDING_ENABLED", raising=False)
        monkeypatch.delenv("REFRESH_TOKEN_EXPIRE_DAYS", raising=False)
        monkeypatch.delenv("REFRESH_TOKEN_ABSOLUTE_MAX_DAYS", raising=False)
        get_settings.cache_clear()


def test_sliding_disabled_keeps_absolute_expiry(session_context):
    db, _factory, _user, session, token = session_context
    original_expiry = session.expires_at

    rotated, _new = rotate_refresh_token(db, token)
    assert rotated.expires_at == original_expiry


def test_legacy_token_blocked_by_cutoff(
    api_client_maria, maria_session_factory, seed_stocks, monkeypatch
):
    client, factory = api_client_maria
    db = factory()
    try:
        user = _make_user(db, username="legacy_user")
        legacy_token = create_access_token(user)  # không có sid
    finally:
        db.close()

    headers = {"Authorization": f"Bearer {legacy_token}"}

    # Mặc định: legacy được chấp nhận (giai đoạn chuyển tiếp).
    response = client.get("/api/auth/me", headers=headers)
    assert response.status_code == 200, response.text

    # Đặt cutoff trong tương lai ⇒ token phát hành trước mốc bị từ chối.
    future = (utcnow_naive() + timedelta(hours=1)).isoformat()
    monkeypatch.setenv("LEGACY_TOKEN_CUTOFF", future)
    get_settings.cache_clear()
    try:
        response = client.get("/api/auth/me", headers=headers)
        assert response.status_code == 401
        assert "legacy_user" not in response.text
    finally:
        monkeypatch.delenv("LEGACY_TOKEN_CUTOFF", raising=False)
        get_settings.cache_clear()

