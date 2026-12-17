"""Integration test price alert & news notification trên MariaDB (Phase 02D).

Dùng **fake push provider** — tuyệt đối không gửi push thật.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.services.push_service import PushResult, set_push_provider
from app.scripts.check_price_alerts import check_price_alerts
from app.scripts.check_news_notifications import (
    cleanup_news_push_logs,
    run_news_notifications,
    send_news_notification,
)

pytestmark = pytest.mark.mariadb


class FakePushProvider:
    def __init__(self, result: PushResult | None = None) -> None:
        self.calls: list[dict] = []
        self.result = result or PushResult(ok=True)

    def send(self, token, title, message, data=None):
        self.calls.append(
            {"token": token, "title": title, "message": message, "data": data}
        )
        if isinstance(self.result, list):
            return self.result.pop(0)
        return self.result


@pytest.fixture()
def fake_push():
    provider = FakePushProvider()
    set_push_provider(provider)
    try:
        yield provider
    finally:
        set_push_provider(None)


def _user(engine, name: str) -> int:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash, is_active) "
            "VALUES (%s, %s, 'x', 1)",
            (name, f"{name}@example.com"),
        )
        return int(
            conn.exec_driver_sql(
                "SELECT id FROM users WHERE username=%s", (name,)
            ).scalar()
        )


def _settings(engine, user_id: int, *, price=1, watchlist=1, news=1):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO notification_settings "
            "(user_id, news_notification, price_notification, "
            "watchlist_notification, system_notification) "
            "VALUES (%s, %s, %s, %s, 1)",
            (user_id, news, price, watchlist),
        )


def _device(engine, user_id: int, token: str):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO push_devices (user_id, expo_push_token, platform, is_active) "
            "VALUES (%s, %s, 'android', 1)",
            (user_id, token),
        )


def _alert(engine, user_id: int, symbol: str, target: float, enabled=1):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO price_alerts "
            "(user_id, symbol, target_price, is_enabled, is_triggered) "
            "VALUES (%s, %s, %s, %s, 0)",
            (user_id, symbol, target, enabled),
        )


def test_price_alert_triggers_once_and_respects_settings(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    user_a = _user(maria_engine, "alert_a")
    user_b = _user(maria_engine, "alert_b")
    user_c = _user(maria_engine, "alert_c")  # không có notification_settings

    _settings(maria_engine, user_a, price=1)
    _settings(maria_engine, user_b, price=0)
    _device(maria_engine, user_a, "ExponentPushToken[a1]")
    _device(maria_engine, user_a, "ExponentPushToken[a2]")
    _device(maria_engine, user_b, "ExponentPushToken[b1]")
    _device(maria_engine, user_c, "ExponentPushToken[c1]")

    _alert(maria_engine, user_a, "AAA", 12000)  # 11000 <= 12000 ⇒ trigger
    _alert(maria_engine, user_b, "AAA", 12000)  # tắt price_notification
    _alert(maria_engine, user_c, "AAA", 12000)  # mặc định bật
    _alert(maria_engine, user_a, "AAA", 9000)  # không chạm ngưỡng
    _alert(maria_engine, user_a, "AAA", 12000, enabled=0)  # disabled

    first = check_price_alerts(session_factory=maria_session_factory)
    assert first["records_affected"] == 2
    assert len(fake_push.calls) == 3  # A 2 thiết bị + C 1 thiết bị

    with maria_engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT user_id, notification_type, current_price, target_price "
            "FROM notifications"
        ).fetchall()
    assert len(rows) == 2
    assert {row[0] for row in rows} == {user_a, user_c}
    assert all(row[1] == "PRICE" for row in rows)
    assert {float(row[2]) for row in rows} == {11000.0}
    assert {float(row[3]) for row in rows} == {12000.0}

    # Chạy lại: không gửi trùng, không tạo notification mới.
    second = check_price_alerts(session_factory=maria_session_factory)
    assert second["records_affected"] == 0
    assert len(fake_push.calls) == 3


def test_price_alert_skips_stale_price(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    user_a = _user(maria_engine, "stale_a")
    _settings(maria_engine, user_a, price=1)
    _device(maria_engine, user_a, "ExponentPushToken[s1]")
    _alert(maria_engine, user_a, "AAA", 12000)

    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE stocks SET updated_at = %s WHERE symbol = 'AAA'",
            (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2),),
        )

    result = check_price_alerts(session_factory=maria_session_factory)
    assert result["records_affected"] == 0
    assert fake_push.calls == []


def test_price_alert_push_failure_and_invalid_token_deactivation(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    provider = FakePushProvider(
        result=PushResult(ok=False, error_code="DeviceNotRegistered")
    )
    set_push_provider(provider)
    try:
        user_a = _user(maria_engine, "pushfail_a")
        _settings(maria_engine, user_a, price=1)
        _device(maria_engine, user_a, "ExponentPushToken[f1]")
        _alert(maria_engine, user_a, "AAA", 12000)

        result = check_price_alerts(session_factory=maria_session_factory)
        assert result["records_affected"] == 1
        assert result["failed"] == 1
        with maria_engine.connect() as conn:
            active = conn.exec_driver_sql(
                "SELECT is_active FROM push_devices "
                "WHERE expo_push_token = 'ExponentPushToken[f1]'"
            ).scalar()
            status = conn.exec_driver_sql(
                "SELECT push_status FROM notifications LIMIT 1"
            ).scalar()
        assert active == 0
        assert status == "failed"
    finally:
        set_push_provider(None)


def _news(engine, news_id: int, published_at: datetime, symbol="AAA"):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO news (id, category_id, stock_symbol, title, content, "
            "published_at, created_at) VALUES (%s, 0, %s, %s, 'nội dung', %s, %s)",
            (news_id, symbol, f"Tin {news_id}", published_at, published_at),
        )


def _watch(engine, user_id: int, stock_id: int):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO watchlists (user_id, stock_id) VALUES (%s, %s)",
            (user_id, stock_id),
        )


def _stock_id(engine, symbol="AAA") -> int:
    with engine.connect() as conn:
        return int(
            conn.exec_driver_sql(
                "SELECT id FROM stocks WHERE symbol=%s", (symbol,)
            ).scalar()
        )


def test_news_notification_dedup_and_settings(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    user_a = _user(maria_engine, "news_a")
    user_b = _user(maria_engine, "news_b")
    user_c = _user(maria_engine, "news_c")
    _settings(maria_engine, user_a, watchlist=1)
    _settings(maria_engine, user_b, watchlist=0)
    _device(maria_engine, user_a, "ExponentPushToken[n1]")
    _device(maria_engine, user_b, "ExponentPushToken[n2]")
    _device(maria_engine, user_c, "ExponentPushToken[n3]")

    stock_id = _stock_id(maria_engine)
    for user_id in (user_a, user_b, user_c):
        _watch(maria_engine, user_id, stock_id)

    _news(
        maria_engine,
        1,
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1),
    )

    first = send_news_notification(1, session_factory=maria_session_factory)
    assert first["sent"] == 2  # A + C; B tắt watchlist
    assert len(fake_push.calls) == 2

    second = send_news_notification(1, session_factory=maria_session_factory)
    assert second["sent"] == 0
    assert second["skipped"] >= 2
    assert len(fake_push.calls) == 2

    with maria_engine.connect() as conn:
        logs = conn.exec_driver_sql("SELECT COUNT(*) FROM news_push_logs").scalar()
    assert logs == 2


def test_news_notification_old_news_not_sent(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    user_a = _user(maria_engine, "old_a")
    _device(maria_engine, user_a, "ExponentPushToken[o1]")
    _watch(maria_engine, user_a, _stock_id(maria_engine))
    _news(
        maria_engine,
        2,
        datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=10),
    )

    stats = send_news_notification(2, session_factory=maria_session_factory)
    assert stats["sent"] == 0
    assert fake_push.calls == []


def test_news_notification_push_failure_bounded_retry(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    """Phase 02E: push lỗi KHÔNG xoá log (tránh gửi lại vô hạn) mà retry có giới hạn."""
    provider = FakePushProvider(result=PushResult(ok=False, error_code="ProviderError", retryable=True))
    set_push_provider(provider)
    try:
        user_a = _user(maria_engine, "nf_a")
        _device(maria_engine, user_a, "ExponentPushToken[nf1]")
        _watch(maria_engine, user_a, _stock_id(maria_engine))
        _news(maria_engine, 3, datetime.now(timezone.utc).replace(tzinfo=None))

        stats = send_news_notification(3, session_factory=maria_session_factory)
        assert stats["sent"] == 0
        assert stats["failed"] == 1

        with maria_engine.connect() as conn:
            row = conn.exec_driver_sql(
                "SELECT status, attempts, next_retry_at FROM news_push_logs"
            ).fetchone()
        assert row is not None, "Log phải được giữ để retry có kiểm soát"
        assert row[0] == "failed"
        assert row[1] == 1
        assert row[2] is not None

        # Gọi lại ngay: dedup (không gửi trùng) và chưa đến hạn retry.
        again = send_news_notification(3, session_factory=maria_session_factory)
        assert again["sent"] == 0
        assert again["skipped"] >= 1

        # Cho log đến hạn retry + provider thành công ⇒ gửi lại đúng 1 lần.
        with maria_engine.begin() as conn:
            conn.exec_driver_sql(
                "UPDATE news_push_logs SET next_retry_at = %s",
                (
                    datetime.now(timezone.utc).replace(tzinfo=None)
                    - timedelta(minutes=1),
                ),
            )
        provider.result = PushResult(ok=True)
        from app.scripts.check_news_notifications import retry_news_notifications

        retried = retry_news_notifications(session_factory=maria_session_factory)
        assert retried["sent"] == 1

        with maria_engine.connect() as conn:
            row = conn.exec_driver_sql(
                "SELECT status, attempts FROM news_push_logs"
            ).fetchone()
        assert row[0] == "sent"
        assert row[1] == 2
    finally:
        set_push_provider(None)


def test_run_news_notifications_dry_run_and_log_cleanup(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    user_a = _user(maria_engine, "run_a")
    _device(maria_engine, user_a, "ExponentPushToken[r1]")
    _watch(maria_engine, user_a, _stock_id(maria_engine))
    _news(maria_engine, 4, datetime.now(timezone.utc).replace(tzinfo=None))

    dry = run_news_notifications(dry_run=True, session_factory=maria_session_factory)
    assert dry["sent"] == 0
    assert fake_push.calls == []

    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO news_push_logs (user_id, news_id, pushed_at) "
            "VALUES (%s, 999, %s)",
            (
                user_a,
                datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=400),
            ),
        )
    deleted = cleanup_news_push_logs(
        retention_days=180, session_factory=maria_session_factory
    )
    assert deleted == 1
