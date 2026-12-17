"""Kiểm thử migration 0003 (direction + push delivery) trên MariaDB test (Task 02/04/05).

Kịch bản:
1. DB "cũ" có sẵn bảng nghiệp vụ nhưng chưa có cột Phase 02E (giống production cũ).
2. ``alembic upgrade head`` ⇒ thêm cột/index, KHÔNG mất dữ liệu alert.
3. ``alembic downgrade 0002_session_token_history`` ⇒ chỉ bỏ cột/index 0003.
4. Chạy lặp ``upgrade head`` phải idempotent.

Chỉ chạy trên database ``stockmate_test_mig*`` (guard đã xác minh loopback).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect

import mariadb_guard

pytestmark = pytest.mark.mariadb

BASE_DIR = Path(__file__).resolve().parents[2]


def _alembic(db_name: str, config, *args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "testing",
            "JWT_SECRET_KEY": config.jwt_secret,
            "DB_HOST": config.host,
            "DB_PORT": str(config.port),
            "DB_NAME": db_name,
            "DB_USER": config.user,
            "DB_PASSWORD": config.password,
            "DATABASE_URL": "",
            "PYTHONPATH": str(BASE_DIR),
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from alembic.config import main; main(sys.argv[1:])",
            *args,
        ],
        cwd=str(BASE_DIR),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def _admin_engine(config):
    return create_engine(config.url, isolation_level="AUTOCOMMIT", pool_pre_ping=True)


def _recreate_db(config, name: str) -> None:
    mariadb_guard._assert_database_name(name)
    engine = _admin_engine(config)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{name}`")
            conn.exec_driver_sql(
                f"CREATE DATABASE `{name}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
    finally:
        engine.dispose()


def _drop_db(config, name: str) -> None:
    engine = _admin_engine(config)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{name}`")
    finally:
        engine.dispose()


@pytest.fixture()
def legacy_db(maria_config):
    name = maria_config.migration_database
    _recreate_db(maria_config, name)
    engine = create_engine(maria_config.url_for(name), pool_pre_ping=True)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE users (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "username VARCHAR(50) NOT NULL UNIQUE, email VARCHAR(255) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash) "
            "VALUES ('legacy_user', 'legacy@example.test', 'x')"
        )
        conn.exec_driver_sql(
            "CREATE TABLE price_alerts (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "user_id BIGINT NOT NULL, symbol VARCHAR(20) NOT NULL, "
            "target_price DECIMAL(15,2) NOT NULL, is_enabled TINYINT(1) NOT NULL DEFAULT 1, "
            "is_triggered TINYINT(1) NOT NULL DEFAULT 0, "
            "last_checked_price DECIMAL(15,2) NULL, triggered_at DATETIME NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
            "ON UPDATE CURRENT_TIMESTAMP) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
        conn.exec_driver_sql(
            "INSERT INTO price_alerts (user_id, symbol, target_price) "
            "VALUES (1, 'AAA', 12000)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE notifications (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "user_id BIGINT NOT NULL, alert_id BIGINT NULL, symbol VARCHAR(20) NULL, "
            "notification_type VARCHAR(30) NULL, title VARCHAR(255) NULL, message TEXT NULL, "
            "current_price DECIMAL(15,2) NULL, target_price DECIMAL(15,2) NULL, "
            "is_read TINYINT(1) NOT NULL DEFAULT 0, push_status VARCHAR(20) NULL, "
            "push_sent_at DATETIME NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP) "
            "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
        conn.exec_driver_sql(
            "CREATE TABLE news_push_logs (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "user_id BIGINT NOT NULL, news_id BIGINT NULL, "
            "pushed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "UNIQUE KEY uq_news_push_logs_user_news (user_id, news_id)) "
            "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
        conn.exec_driver_sql(
            "CREATE TABLE push_devices (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "user_id BIGINT NOT NULL, expo_push_token VARCHAR(191) NOT NULL, "
            "platform VARCHAR(20) NULL, device_name VARCHAR(100) NULL, "
            "is_active TINYINT(1) NOT NULL DEFAULT 1, last_seen_at DATETIME NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
            "ON UPDATE CURRENT_TIMESTAMP) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        )
    yield name, engine
    engine.dispose()
    _drop_db(maria_config, name)


def test_migration_0003_adds_and_removes_columns(maria_config, legacy_db):
    name, engine = legacy_db

    upgrade = _alembic(name, maria_config, "upgrade", "head")
    assert upgrade.returncode == 0, upgrade.stderr

    inspector = inspect(engine)
    assert "direction" in {
        c["name"] for c in inspector.get_columns("price_alerts")
    }
    notification_columns = {
        c["name"] for c in inspector.get_columns("notifications")
    }
    assert {
        "push_attempts",
        "push_next_retry_at",
        "push_ticket_id",
        "push_receipt_status",
    } <= notification_columns
    assert {
        "status",
        "attempts",
        "next_retry_at",
        "ticket_id",
        "receipt_status",
    } <= {c["name"] for c in inspector.get_columns("news_push_logs")}
    assert "last_ticket_id" in {
        c["name"] for c in inspector.get_columns("push_devices")
    }

    with engine.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT symbol, target_price, direction FROM price_alerts"
        ).one()
    assert row[0] == "AAA"
    assert float(row[1]) == 12000.0
    assert row[2] == "DOWN"

    # Chạy lặp phải idempotent.
    again = _alembic(name, maria_config, "upgrade", "head")
    assert again.returncode == 0, again.stderr

    downgrade = _alembic(
        name, maria_config, "downgrade", "0002_session_token_history"
    )
    assert downgrade.returncode == 0, downgrade.stderr

    inspector = inspect(engine)
    assert "direction" not in {
        c["name"] for c in inspector.get_columns("price_alerts")
    }
    # Dữ liệu alert vẫn còn sau downgrade.
    with engine.connect() as conn:
        count = conn.exec_driver_sql("SELECT COUNT(*) FROM price_alerts").scalar()
    assert count == 1

    # Upgrade lại để DB test kết thúc ở head.
    reupgrade = _alembic(name, maria_config, "upgrade", "head")
    assert reupgrade.returncode == 0, reupgrade.stderr
