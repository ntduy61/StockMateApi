"""Integration test cảnh báo UP/DOWN trên MariaDB (Phase 02E / Task 04).

Dùng fake push provider (không gửi push thật). Kiểm tra:
- UP: giá tăng tới/vượt ngưỡng; DOWN: giá giảm tới/bằng ngưỡng.
- Giá bằng ngưỡng kích hoạt cả hai hướng (đúng định nghĩa).
- Legacy row/không có direction ⇒ DOWN (tương thích Android cũ).
- Alert disabled / price_notification=0 / giá stale ⇒ không gửi.
- Cron chạy lặp không gửi trùng.
- Nhiều user cùng symbol nhận thông báo riêng.
- Push thất bại có mã chết ⇒ failed, token bị vô hiệu hoá.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.scripts.check_price_alerts import check_price_alerts
from app.services.push_service import PushResult, set_push_provider

pytestmark = pytest.mark.mariadb


class FakePushProvider:
    def __init__(self, result: PushResult | None = None) -> None:
        self.calls: list[dict] = []
        self.result = result or PushResult(ok=True, ticket_id="ticket-ok")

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


def _settings(engine, user_id: int, *, price=1):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO notification_settings "
            "(user_id, news_notification, price_notification, "
            "watchlist_notification, system_notification) "
            "VALUES (%s, 1, %s, 1, 1)",
            (user_id, price),
        )


def _device(engine, user_id: int, token: str):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO push_devices (user_id, expo_push_token, platform, is_active) "
            "VALUES (%s, %s, 'android', 1)",
            (user_id, token),
        )


def _alert(
    engine,
    user_id: int,
    symbol: str,
    target: float,
    *,
    direction="DOWN",
    enabled=1,
):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO price_alerts "
            "(user_id, symbol, target_price, direction, is_enabled, is_triggered) "
            "VALUES (%s, %s, %s, %s, %s, 0)",
            (user_id, symbol, target, direction, enabled),
        )


def test_direction_up_down_thresholds(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    up_hit = _user(maria_engine, "dir_up_hit")
    down_hit = _user(maria_engine, "dir_down_hit")
    up_miss = _user(maria_engine, "dir_up_miss")
    down_miss = _user(maria_engine, "dir_down_miss")

    for user_id in (up_hit, down_hit, up_miss, down_miss):
        _settings(maria_engine, user_id, price=1)
        _device(maria_engine, user_id, f"ExponentPushToken[{user_id}]")

    # current_price AAA = 11.000 (VNĐ)
    _alert(maria_engine, up_hit, "AAA", 10000, direction="UP")      # 11000 >= 10000
    _alert(maria_engine, down_hit, "AAA", 12000, direction="DOWN")  # 11000 <= 12000
    _alert(maria_engine, up_miss, "AAA", 12000, direction="UP")     # 11000 < 12000
    _alert(maria_engine, down_miss, "AAA", 9000, direction="DOWN")  # 11000 > 9000

    result = check_price_alerts(session_factory=maria_session_factory)
    assert result["records_affected"] == 2
    assert len(fake_push.calls) == 2

    with maria_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT user_id, title FROM notifications ORDER BY user_id")
        ).all()
    titles = {row[0]: row[1] for row in rows}
    assert {row[0] for row in rows} == {up_hit, down_hit}
    assert "tăng" in titles[up_hit]
    assert "giảm" in titles[down_hit]


def test_equality_triggers_both_directions(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    up_user = _user(maria_engine, "eq_up")
    down_user = _user(maria_engine, "eq_down")
    for user_id in (up_user, down_user):
        _settings(maria_engine, user_id, price=1)
        _device(maria_engine, user_id, f"ExponentPushToken[eq{user_id}]")

    _alert(maria_engine, up_user, "AAA", 11000, direction="UP")
    _alert(maria_engine, down_user, "AAA", 11000, direction="DOWN")

    result = check_price_alerts(session_factory=maria_session_factory)
    assert result["records_affected"] == 2


def test_legacy_alert_defaults_to_down(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    legacy_user = _user(maria_engine, "legacy_dir")
    _settings(maria_engine, legacy_user, price=1)
    _device(maria_engine, legacy_user, "ExponentPushToken[legacy]")

    # Không set direction ⇒ cột DEFAULT 'DOWN' (tương thích alert cũ).
    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO price_alerts (user_id, symbol, target_price, "
            "is_enabled, is_triggered) VALUES (%s, 'AAA', 12000, 1, 0)",
            (legacy_user,),
        )

    result = check_price_alerts(session_factory=maria_session_factory)
    assert result["records_affected"] == 1

    with maria_engine.connect() as conn:
        direction = conn.exec_driver_sql(
            "SELECT direction FROM price_alerts WHERE user_id=%s", (legacy_user,)
        ).scalar()
    assert direction == "DOWN"


def test_disabled_alert_and_notification_off_not_sent(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    disabled_user = _user(maria_engine, "dir_disabled")
    off_user = _user(maria_engine, "dir_off")

    _settings(maria_engine, disabled_user, price=1)
    _settings(maria_engine, off_user, price=0)
    _device(maria_engine, disabled_user, "ExponentPushToken[dis]")
    _device(maria_engine, off_user, "ExponentPushToken[off]")

    _alert(maria_engine, disabled_user, "AAA", 12000, direction="DOWN", enabled=0)
    _alert(maria_engine, off_user, "AAA", 12000, direction="DOWN")

    result = check_price_alerts(session_factory=maria_session_factory)
    assert result["records_affected"] == 0
    assert fake_push.calls == []


def test_stale_price_and_duplicate_cron(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    stale_user = _user(maria_engine, "dir_stale")
    _settings(maria_engine, stale_user, price=1)
    _device(maria_engine, stale_user, "ExponentPushToken[stale]")
    _alert(maria_engine, stale_user, "AAA", 12000, direction="DOWN")

    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE stocks SET updated_at = %s WHERE symbol = 'AAA'",
            (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2),),
        )

    assert (
        check_price_alerts(session_factory=maria_session_factory)[
            "records_affected"
        ]
        == 0
    )

    # Giá mới ⇒ trigger đúng 1 lần; chạy lại không gửi trùng.
    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE stocks SET updated_at = %s WHERE symbol = 'AAA'",
            (datetime.now(timezone.utc).replace(tzinfo=None),),
        )

    first = check_price_alerts(session_factory=maria_session_factory)
    second = check_price_alerts(session_factory=maria_session_factory)
    assert first["records_affected"] == 1
    assert second["records_affected"] == 0
    assert len(fake_push.calls) == 1


def test_multi_user_same_symbol_isolated(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    user_a = _user(maria_engine, "multi_a")
    user_b = _user(maria_engine, "multi_b")
    for user_id in (user_a, user_b):
        _settings(maria_engine, user_id, price=1)
        _device(maria_engine, user_id, f"ExponentPushToken[multi{user_id}]")

    _alert(maria_engine, user_a, "AAA", 12000, direction="DOWN")
    _alert(maria_engine, user_b, "AAA", 10000, direction="UP")

    result = check_price_alerts(session_factory=maria_session_factory)
    assert result["records_affected"] == 2

    with maria_engine.connect() as conn:
        pairs = conn.execute(
            text("SELECT user_id, alert_id FROM notifications ORDER BY user_id")
        ).all()
    assert {row[0] for row in pairs} == {user_a, user_b}
    assert all(row[1] is not None for row in pairs)


def test_push_failure_dead_token_marks_failed_and_deactivates(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    provider = FakePushProvider(
        result=PushResult(ok=False, error_code="DeviceNotRegistered")
    )
    set_push_provider(provider)
    try:
        user_a = _user(maria_engine, "dir_dead")
        _settings(maria_engine, user_a, price=1)
        _device(maria_engine, user_a, "ExponentPushToken[dead]")
        _alert(maria_engine, user_a, "AAA", 12000, direction="DOWN")

        result = check_price_alerts(session_factory=maria_session_factory)
        assert result["records_affected"] == 1
        assert result["failed"] == 1

        with maria_engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT push_status, push_attempts, push_next_retry_at "
                    "FROM notifications LIMIT 1"
                )
            ).one()
            active = conn.exec_driver_sql(
                "SELECT is_active FROM push_devices "
                "WHERE expo_push_token='ExponentPushToken[dead]'"
            ).scalar()
        assert row[0] == "failed"
        assert row[1] == 1
        # Lỗi token chết KHÔNG retry (đã vô hiệu hoá thiết bị).
        assert row[2] is None
        assert active == 0
    finally:
        set_push_provider(None)
