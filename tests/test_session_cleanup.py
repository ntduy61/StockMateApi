"""Kiểm thử cleanup phiên & batch deletion (Phase 02D / Task 12)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.scripts.cleanup_sessions import main as cleanup_main
from app.services.session_service import cleanup_expired_sessions


def _ts(days: int) -> str:
    return (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=days)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _seed(factory):
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO users (username, email, password_hash) "
                "VALUES ('cleanup_user', 'cleanup@example.com', 'x')"
            )
        )
        db.commit()
        user_id = int(
            db.execute(text("SELECT id FROM users WHERE username='cleanup_user'")).scalar()
        )
        rows = [
            ("hash-old-expired", _ts(-40), None),
            ("hash-old-revoked", _ts(30), _ts(-40)),
            ("hash-active", _ts(30), None),
        ]
        for hash_value, expires, revoked in rows:
            db.execute(
                text(
                    "INSERT INTO user_sessions "
                    "(user_id, refresh_token_hash, token_family_id, created_at, "
                    "expires_at, revoked_at) "
                    "VALUES (:u, :h, 'fam', :c, :e, :r)"
                ),
                {
                    "u": user_id,
                    "h": hash_value,
                    "c": _ts(-60),
                    "e": expires,
                    "r": revoked,
                },
            )
            session_id = int(
                db.execute(
                    text(
                        "SELECT id FROM user_sessions WHERE refresh_token_hash=:h"
                    ),
                    {"h": hash_value},
                ).scalar()
            )
            db.execute(
                text(
                    "INSERT INTO user_session_token_history "
                    "(session_id, token_hash, replaced_at) "
                    "VALUES (:s, :th, :t)"
                ),
                {
                    "s": session_id,
                    "th": f"hist-{hash_value}",
                    "t": _ts(-40),
                },
            )
        db.commit()
        return user_id
    finally:
        db.close()


def test_cleanup_dry_run_then_delete(api_client):
    _client, factory = api_client
    user_id = _seed(factory)

    db = factory()
    try:
        preview = cleanup_expired_sessions(db, dry_run=True)
        assert preview["sessions_deleted"] == 2
        # Cả 3 bản ghi history đều cũ hơn retention (kể cả phiên còn active).
        assert preview["token_history_deleted"] == 3

        deleted = cleanup_expired_sessions(db, batch_size=1)
        assert deleted["sessions_deleted"] == 2
        assert deleted["token_history_deleted"] == 3

        remaining = db.execute(
            text("SELECT refresh_token_hash FROM user_sessions WHERE user_id=:u"),
            {"u": user_id},
        ).scalars().all()
        assert remaining == ["hash-active"]
        assert db.execute(
            text("SELECT COUNT(*) FROM users WHERE id=:u"), {"u": user_id}
        ).scalar() == 1
    finally:
        db.close()


def test_cleanup_cli_json_and_exit_codes(api_client, capsys):
    _client, factory = api_client
    _seed(factory)

    result = cleanup_main(
        ["--dry-run", "--json", "--batch-size", "1"],
        session_factory=factory,
    )
    assert result["exit_code"] == 0
    out = capsys.readouterr().out
    assert '"mode": "DRY-RUN"' in out
    assert '"sessions_deleted": 2' in out

    result = cleanup_main(["--json"], session_factory=factory)
    assert result["exit_code"] == 0
    assert result["sessions_deleted"] == 2


def test_cleanup_max_batches_limits_work(api_client):
    _client, factory = api_client
    _seed(factory)
    db = factory()
    try:
        result = cleanup_expired_sessions(db, batch_size=1, max_batches=1)
        # Chỉ xoá 1 lô lịch sử; dữ liệu còn lại để lần chạy sau.
        assert result["token_history_deleted"] == 1
        assert result["sessions_deleted"] == 0
    finally:
        db.close()
