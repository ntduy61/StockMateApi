"""Kiểm thử môi trường MariaDB test + guard fail-safe (Phase 02C — Task 02/03).

Nhóm test này KHÔNG chạy nếu chưa cấu hình `.env.test` (hoặc biến môi trường
``STOCKMATE_MARIADB_TEST=1``). Guard phải **từ chối** cấu hình không an toàn —
đây là phần quan trọng nhất: test không bao giờ được chạm database khác.
"""

from __future__ import annotations

import pytest

import mariadb_guard

pytestmark = pytest.mark.mariadb


# --------------------------------------------------------------------- guard
def test_guard_rejects_non_loopback_host(monkeypatch, tmp_path):
    monkeypatch.setattr(mariadb_guard, "ENV_TEST_FILE", tmp_path / "missing.env")
    monkeypatch.setenv("STOCKMATE_MARIADB_TEST", "1")
    monkeypatch.setenv("STOCKMATE_TEST_DB_HOST", "203.0.113.10")
    monkeypatch.setenv("STOCKMATE_TEST_DB_PASSWORD", "x")

    with pytest.raises(mariadb_guard.UnsafeTestEnvironment):
        mariadb_guard.load_config()


def test_guard_rejects_production_database_name(monkeypatch, tmp_path):
    monkeypatch.setattr(mariadb_guard, "ENV_TEST_FILE", tmp_path / "missing.env")
    monkeypatch.setenv("STOCKMATE_MARIADB_TEST", "1")
    monkeypatch.setenv("STOCKMATE_TEST_DB_HOST", "127.0.0.1")
    monkeypatch.setenv("STOCKMATE_TEST_DB_NAME", "stockmate")
    monkeypatch.setenv("STOCKMATE_TEST_DB_PASSWORD", "x")

    with pytest.raises(mariadb_guard.UnsafeTestEnvironment):
        mariadb_guard.load_config()


def test_guard_rejects_non_test_user(monkeypatch, tmp_path):
    monkeypatch.setattr(mariadb_guard, "ENV_TEST_FILE", tmp_path / "missing.env")
    monkeypatch.setenv("STOCKMATE_MARIADB_TEST", "1")
    monkeypatch.setenv("STOCKMATE_TEST_DB_HOST", "127.0.0.1")
    monkeypatch.setenv("STOCKMATE_TEST_DB_NAME", "stockmate_test")
    monkeypatch.setenv("STOCKMATE_TEST_DB_USER", "root")
    monkeypatch.setenv("STOCKMATE_TEST_DB_PASSWORD", "x")

    with pytest.raises(mariadb_guard.UnsafeTestEnvironment):
        mariadb_guard.load_config()


def test_guard_requires_password(monkeypatch, tmp_path):
    monkeypatch.setattr(mariadb_guard, "ENV_TEST_FILE", tmp_path / "missing.env")
    monkeypatch.setenv("STOCKMATE_MARIADB_TEST", "1")
    monkeypatch.delenv("STOCKMATE_TEST_DB_PASSWORD", raising=False)

    with pytest.raises(mariadb_guard.UnsafeTestEnvironment):
        mariadb_guard.load_config()


def test_guard_disabled_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(mariadb_guard, "ENV_TEST_FILE", tmp_path / "missing.env")
    monkeypatch.delenv("STOCKMATE_MARIADB_TEST", raising=False)

    assert mariadb_guard.load_config() is None


# --------------------------------------------------------------- environment
def test_connected_database_is_test_database(maria_config, maria_engine):
    with maria_engine.connect() as conn:
        current = conn.exec_driver_sql("SELECT DATABASE()").scalar()
        version = conn.exec_driver_sql("SELECT VERSION()").scalar()

    assert current == maria_config.database
    assert current.startswith(mariadb_guard.DB_PREFIX)
    assert "mariadb" in version.lower()


def test_schema_tables_created(maria_engine):
    expected = {
        "users",
        "user_sessions",
        "user_session_token_history",
        "stocks",
        "stock_prices",
        "stock_financials",
        "stock_valuations",
        "watchlists",
        "investment_portfolios",
        "investment_transactions",
        "investment_fee_settings",
        "price_alerts",
        "push_devices",
        "notifications",
        "notification_settings",
        "news_push_logs",
        "watchlist_price_alert_logs",
        "sync_logs",
    }
    with maria_engine.connect() as conn:
        rows = conn.exec_driver_sql("SHOW TABLES").fetchall()
    existing = {row[0] for row in rows}
    missing = expected - existing
    assert not missing, f"Thiếu bảng trong schema test: {sorted(missing)}"


def test_tables_use_utf8mb4(maria_engine):
    with maria_engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT table_name, table_collation FROM information_schema.tables "
            "WHERE table_schema = DATABASE()"
        ).fetchall()
    assert rows
    wrong = [name for name, collation in rows if not (collation or "").startswith("utf8mb4")]
    assert not wrong, f"Bảng không dùng utf8mb4: {wrong}"


def test_clean_db_truncates_between_tests(clean_db, maria_engine):
    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash) "
            "VALUES ('tmp_user', 'tmp@example.test', 'x')"
        )
        count = conn.exec_driver_sql("SELECT COUNT(*) FROM users").scalar()
    assert count == 1
