"""Hàng đợi thông báo tin tức bền vững (ADMIN05A / TASK 03) — SQLite offline.

Kiểm tra: enqueue idempotent theo ``news_id``, chỉ tin mới & đủ mới mới xếp hàng,
worker xử lý tuần tự không lặp, tin cũ bị bỏ qua (không phát hành loạt dữ liệu
lịch sử), lỗi được retry có backoff + giới hạn số lần, claim độc quyền theo lease.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import db_factory
from sqlalchemy import text

from app.services.news_ingest import enqueue_news_notify
from app.services.news_notify_queue import (
    _claim,
    process_news_notify_queue,
    queue_stats,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _factory():
    engine = db_factory.create_sqlite_engine()
    return db_factory.create_session_factory(engine)


def _insert_news(db, *, title="Tin test", published_at=None) -> int:
    result = db.execute(
        text(
            "INSERT INTO news (category_id, stock_symbol, title, source, "
            "source_url, source_url_hash, published_at) "
            "VALUES (1, 'FPT', :title, 'CafeF', :url, :url_hash, :published_at)"
        ),
        {
            "title": title,
            "url": f"https://cafef.vn/{title.replace(' ', '-').lower()}.chn",
            "url_hash": f"hash-{title}",
            "published_at": published_at or _utcnow(),
        },
    )
    db.commit()
    return int(result.lastrowid)


def test_enqueue_is_unique_and_worker_processes_once():
    factory = _factory()
    db = factory()
    try:
        news_id = _insert_news(db, title="Tin moi")
        assert enqueue_news_notify(db, news_id) is True
        db.commit()
        assert enqueue_news_notify(db, news_id) is False
        db.commit()
        rows = db.execute(text("SELECT COUNT(*) FROM news_notify_queue")).scalar()
        assert int(rows) == 1
    finally:
        db.close()

    calls: list[int] = []

    def notifier(news_id: int, **kwargs):
        calls.append(news_id)
        return {"users": 1, "sent": 1, "failed": 0, "skipped": 0}

    first = process_news_notify_queue(
        session_factory=factory, notifier=notifier, limit=10
    )
    assert first["checked"] == 1 and first["done"] == 1
    assert calls == [news_id]

    second = process_news_notify_queue(
        session_factory=factory, notifier=notifier, limit=10
    )
    assert second["checked"] == 0 and second["done"] == 0
    assert calls == [news_id]

    db = factory()
    try:
        status = db.execute(
            text("SELECT status FROM news_notify_queue WHERE news_id = :id"),
            {"id": news_id},
        ).scalar()
        assert status == "done"
        assert queue_stats(db)["done"] == 1
    finally:
        db.close()


def test_old_news_is_skipped_without_notification(settings_env):
    settings_env(NEWS_NOTIFICATION_MAX_AGE_HOURS=48)
    factory = _factory()
    db = factory()
    try:
        old_id = _insert_news(
            db, title="Tin cu", published_at=_utcnow() - timedelta(hours=100)
        )
        enqueue_news_notify(db, old_id)
        db.commit()
    finally:
        db.close()

    calls: list[int] = []

    def notifier(news_id: int, **kwargs):
        calls.append(news_id)
        return {}

    result = process_news_notify_queue(
        session_factory=factory, notifier=notifier, limit=10
    )
    assert result["checked"] == 1 and result["skipped"] == 1
    assert calls == []
    db = factory()
    try:
        status = db.execute(
            text("SELECT status, last_error FROM news_notify_queue")
        ).mappings().first()
        assert status["status"] == "skipped"
        assert status["last_error"] == "news_too_old"
    finally:
        db.close()


def test_worker_retries_with_backoff_and_stops_at_max_attempts(settings_env):
    settings_env(
        NEWS_NOTIFY_QUEUE_MAX_ATTEMPTS=3,
        NEWS_NOTIFY_QUEUE_BACKOFF_MINUTES=5,
        NEWS_NOTIFY_QUEUE_LEASE_MINUTES=5,
        NEWS_NOTIFICATION_MAX_AGE_HOURS=48,
    )
    factory = _factory()
    db = factory()
    try:
        news_id = _insert_news(db, title="Tin loi")
        enqueue_news_notify(db, news_id)
        db.commit()
    finally:
        db.close()

    calls: list[int] = []

    def failing(news_id: int, **kwargs):
        calls.append(news_id)
        raise RuntimeError("fan-out lỗi")

    base = _utcnow()
    first = process_news_notify_queue(
        session_factory=factory, notifier=failing, now=base
    )
    assert first["retried"] == 1 and len(calls) == 1
    db = factory()
    try:
        row = db.execute(
            text("SELECT status, attempts, next_retry_at FROM news_notify_queue")
        ).mappings().first()
        assert row["status"] == "pending" and int(row["attempts"]) == 1
        assert row["next_retry_at"] is not None
    finally:
        db.close()

    # Chưa đến hạn retry ⇒ không chạy lại.
    early = process_news_notify_queue(
        session_factory=factory, notifier=failing, now=base + timedelta(minutes=1)
    )
    assert early["checked"] == 0

    second = process_news_notify_queue(
        session_factory=factory, notifier=failing, now=base + timedelta(minutes=10)
    )
    assert second["retried"] == 1 and len(calls) == 2

    final = process_news_notify_queue(
        session_factory=factory, notifier=failing, now=base + timedelta(minutes=40)
    )
    assert final["failed"] == 1 and len(calls) == 3
    db = factory()
    try:
        row = db.execute(
            text("SELECT status, attempts FROM news_notify_queue")
        ).mappings().first()
        assert row["status"] == "failed" and int(row["attempts"]) == 3
    finally:
        db.close()

    # Hết lượt ⇒ không thử nữa.
    after = process_news_notify_queue(
        session_factory=factory, notifier=failing, now=base + timedelta(hours=5)
    )
    assert after["checked"] == 0 and len(calls) == 3


def test_claim_is_exclusive_until_lease_expires():
    factory = _factory()
    db = factory()
    try:
        news_id = _insert_news(db, title="Tin lease")
        enqueue_news_notify(db, news_id)
        db.commit()
        row_id = int(db.execute(text("SELECT id FROM news_notify_queue")).scalar())
        now = _utcnow()
        assert _claim(db, row_id, now) is True
        # Worker thứ 2 không giành được khi lease còn hạn.
        assert _claim(db, row_id, now + timedelta(seconds=30)) is False
        # Hết lease ⇒ worker khác được phép tiếp quản (attempts tăng).
        assert _claim(db, row_id, now + timedelta(minutes=30)) is True
        attempts = db.execute(
            text("SELECT attempts FROM news_notify_queue WHERE id = :id"),
            {"id": row_id},
        ).scalar()
        assert int(attempts) == 2
    finally:
        db.close()