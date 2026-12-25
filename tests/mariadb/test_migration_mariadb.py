"""Kiểm thử Alembic trên MariaDB test thật (Phase 02C — Task 04).

Phạm vi:
- ``upgrade head`` trên DB test có sẵn bảng ``users``.
- Kiểm tra bảng/cột/index/unique constraint thực tế sau migration.
- ``downgrade -1`` chỉ drop bảng lịch sử token (giữ user_sessions + dữ liệu).
- ``downgrade -1`` tiếp theo drop user_sessions; ``upgrade head`` lại thành công.
- DB có sẵn bảng ``user_sessions`` ngoài Alembic ⇒ upgrade không tạo lại/làm mất dữ liệu.
- DB có ``user_sessions`` thiếu cột ⇒ upgrade **thất bại rõ ràng** (không tự ALTER).

Mọi thao tác chỉ trên database ``stockmate_test_mig*`` (guard đã xác minh loopback).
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
    """Chạy Alembic CLI trong subprocess với biến môi trường test tường minh."""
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


def _engine_for(config, name: str):
    return create_engine(config.url_for(name), pool_pre_ping=True)


@pytest.fixture()
def migration_db(maria_config):
    name = maria_config.migration_database
    _recreate_db(maria_config, name)
    engine = _engine_for(maria_config, name)
    # Schema tối thiểu cần cho FK của migration 0001.
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE users (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                username VARCHAR(50) NOT NULL UNIQUE,
                email VARCHAR(255) NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash) "
            "VALUES ('mig_user', 'mig@example.test', 'x')"
        )
    yield name, engine
    engine.dispose()
    _drop_db(maria_config, name)



def test_upgrade_head_creates_schema(maria_config, migration_db):
    name, engine = migration_db

    result = _alembic(name, maria_config, "upgrade", "head")
    assert result.returncode == 0, result.stderr

    inspector = inspect(engine)
    assert inspector.has_table("user_sessions")
    assert inspector.has_table("user_session_token_history")
    assert inspector.has_table("alembic_version")

    columns = {c["name"]: c for c in inspector.get_columns("user_sessions")}
    for required in (
        "refresh_token_hash",
        "previous_token_hash",
        "token_family_id",
        "expires_at",
        "revoked_at",
        "revoked_reason",
        "last_used_at",
        "created_at",
    ):
        assert required in columns, required
    assert columns["refresh_token_hash"]["nullable"] is False
    assert columns["expires_at"]["nullable"] is False

    indexes = {index["name"] for index in inspector.get_indexes("user_sessions")}
    assert {
        "idx_user_sessions_user",
        "idx_user_sessions_family",
        "idx_user_sessions_expires",
    } <= indexes
    assert any(index["unique"] for index in inspector.get_indexes("user_sessions"))

    history_indexes = {
        index["name"] for index in inspector.get_indexes("user_session_token_history")
    }
    assert "idx_session_history_session" in history_indexes

    # ADMIN02 — migration 0004: bảng nhật ký quản trị (tương thích MariaDB 10.1.48).
    assert inspector.has_table("admin_audit_logs")
    audit_columns = {c["name"] for c in inspector.get_columns("admin_audit_logs")}
    assert {
        "id",
        "admin_user_id",
        "admin_username",
        "action",
        "target_user_id",
        "target_username",
        "details",
        "ip_address",
        "created_at",
    } <= audit_columns
    audit_indexes = {index["name"] for index in inspector.get_indexes("admin_audit_logs")}
    assert {
        "idx_admin_audit_created",
        "idx_admin_audit_admin",
        "idx_admin_audit_target",
        "idx_admin_audit_action",
    } <= audit_indexes

    # ADMIN05A — migration 0005: bảng collector + hàng đợi thông báo bền vững.
    for table in (
        "collector_credentials",
        "collector_request_nonces",
        "collector_jobs",
        "collector_sync_results",
        "collector_heartbeats",
        "news_notify_queue",
    ):
        assert inspector.has_table(table), table
    notify_indexes = {
        index["name"] for index in inspector.get_indexes("news_notify_queue")
    }
    assert "idx_news_notify_queue_status" in notify_indexes
    assert any(
        index.get("unique") or index.get("name") == "uq_news_notify_queue_news"
        for index in inspector.get_indexes("news_notify_queue")
    ) or any(
        constraint.get("name") == "uq_news_notify_queue_news"
        for constraint in inspector.get_unique_constraints("news_notify_queue")
    )
    job_indexes = {index["name"] for index in inspector.get_indexes("collector_jobs")}
    assert {"idx_collector_jobs_status", "idx_collector_jobs_lease"} <= job_indexes

    # ADMIN05B — migration 0006: lease token/tiến độ + tài nguyên + lịch tác vụ.
    assert inspector.has_table("collector_task_schedules")
    job_columns = {c["name"] for c in inspector.get_columns("collector_jobs")}
    assert {
        "lease_token",
        "cancel_requested",
        "priority",
        "progress_current",
        "progress_total",
        "progress_message",
        "progress_updated_at",
    } <= job_columns
    heartbeat_columns = {
        c["name"] for c in inspector.get_columns("collector_heartbeats")
    }
    assert {
        "queue_dead",
        "cpu_percent",
        "memory_percent",
        "mem_used_bytes",
        "mem_total_bytes",
        "disk_percent",
        "disk_free_bytes",
        "disk_total_bytes",
        "load_avg_1m",
    } <= heartbeat_columns
    job_indexes = {index["name"] for index in inspector.get_indexes("collector_jobs")}
    assert {
        "idx_collector_jobs_priority",
        "idx_collector_jobs_finished",
    } <= job_indexes

    # ADMIN05B (Data Sync Management) — migration 0007: job engine + lịch + nguồn + worker + chất lượng.
    for table in (
        "sync_jobs",
        "sync_job_items",
        "sync_job_logs",
        "sync_schedules",
        "data_sources",
        "data_source_capabilities",
        "data_source_priorities",
        "sync_workers",
        "data_quality_issues",
    ):
        assert inspector.has_table(table), table
    sync_job_indexes = {index["name"] for index in inspector.get_indexes("sync_jobs")}
    assert {
        "idx_sync_jobs_status_priority",
        "idx_sync_jobs_type_created",
        "idx_sync_jobs_status_heartbeat",
        "idx_sync_jobs_schedule",
    } <= sync_job_indexes
    sync_job_columns = {c["name"] for c in inspector.get_columns("sync_jobs")}
    assert {
        "active_dedupe_key",
        "lease_token",
        "heartbeat_at",
        "progress_percent",
        "records_updated",
        "cancel_requested",
    } <= sync_job_columns
    assert {
        "idx_sync_job_items_job_status",
        "idx_sync_job_items_symbol",
    } <= {index["name"] for index in inspector.get_indexes("sync_job_items")}
    assert "idx_sync_schedules_due" in {
        index["name"] for index in inspector.get_indexes("sync_schedules")
    }
    assert "idx_data_sources_status" in {
        index["name"] for index in inspector.get_indexes("data_sources")
    }
    assert {
        "idx_dq_issues_status_severity",
        "idx_dq_issues_check",
        "idx_dq_issues_symbol",
    } <= {index["name"] for index in inspector.get_indexes("data_quality_issues")}

    with engine.connect() as conn:
        revision = conn.exec_driver_sql(
            "SELECT version_num FROM alembic_version"
        ).scalar()
    assert revision == "0008_unified_sync_control"

    # ADMIN05C — migration 0008: khóa scheduler dùng chung + cột tiến độ/tài nguyên.
    inspector = inspect(engine)
    assert inspector.has_table("sync_control_locks")
    assert {index["name"] for index in inspector.get_indexes("sync_control_locks")} >= {
        "idx_sync_control_locks_expires"
    }
    job_columns = {column["name"] for column in inspector.get_columns("sync_jobs")}
    assert {"progress_message", "checkpoint"} <= job_columns
    item_columns = {column["name"] for column in inspector.get_columns("sync_job_items")}
    assert "last_heartbeat_at" in item_columns
    worker_columns = {column["name"] for column in inspector.get_columns("sync_workers")}
    assert {"transport", "platform", "cpu_percent", "outbox_pending"} <= worker_columns


def test_downgrade_and_upgrade_again_preserve_account_data(maria_config, migration_db):
    name, engine = migration_db
    assert _alembic(name, maria_config, "upgrade", "head").returncode == 0

    # Dữ liệu mẫu: 1 user + 1 session + 1 lịch sử token.
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO user_sessions (user_id, refresh_token_hash, "
            "token_family_id, expires_at) VALUES (1, 'hash-a', 'family-a', "
            "'2030-01-01 00:00:00')"
        )
        session_id = conn.exec_driver_sql("SELECT id FROM user_sessions").scalar()
        conn.exec_driver_sql(
            "INSERT INTO user_session_token_history (session_id, token_hash) "
            "VALUES (%s, 'hash-old')",
            (session_id,),
        )

    # downgrade về 0001: 0004 drop bảng nhật ký quản trị; 0003 là no-op + drop history.
    result = _alembic(
        name, maria_config, "downgrade", "0001_user_sessions"
    )
    assert result.returncode == 0, result.stderr
    inspector = inspect(engine)
    assert not inspector.has_table("user_session_token_history")
    assert not inspector.has_table("admin_audit_logs")
    # ADMIN05B (Data Sync Management): 0007 downgrade drop đúng các bảng job engine.
    for table in (
        "sync_jobs",
        "sync_job_items",
        "sync_job_logs",
        "sync_schedules",
        "data_sources",
        "data_source_capabilities",
        "data_source_priorities",
        "sync_workers",
        "data_quality_issues",
    ):
        assert not inspector.has_table(table), table
    # ADMIN05C: 0008 downgrade bỏ bảng khóa scheduler dùng chung.
    assert not inspector.has_table("sync_control_locks")
    # ADMIN05A: 0005 downgrade drop đúng các bảng collector/hàng đợi.
    assert not inspector.has_table("collector_task_schedules")
    for table in (
        "collector_credentials",
        "collector_request_nonces",
        "collector_jobs",
        "collector_sync_results",
        "collector_heartbeats",
        "news_notify_queue",
    ):
        assert not inspector.has_table(table), table
    assert inspector.has_table("user_sessions")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM user_sessions").scalar() == 1
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM users").scalar() == 1

    # upgrade lại: bảng lịch sử + nhật ký được tạo lại, dữ liệu cũ còn nguyên
    assert _alembic(name, maria_config, "upgrade", "head").returncode == 0
    assert inspect(engine).has_table("user_session_token_history")
    assert inspect(engine).has_table("admin_audit_logs")


def test_downgrade_then_drop_sessions_does_not_touch_users(maria_config, migration_db):
    name, engine = migration_db
    assert _alembic(name, maria_config, "upgrade", "head").returncode == 0
    # Về base: chạy downgrade 0003 (no-op nếu không có bảng nghiệp vụ) → 0002 → 0001.
    result = _alembic(name, maria_config, "downgrade", "base")
    assert result.returncode == 0, result.stderr

    inspector = inspect(engine)
    assert not inspector.has_table("user_sessions")
    assert inspector.has_table("users")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM users").scalar() == 1


def test_upgrade_is_idempotent_when_user_sessions_exists(maria_config, migration_db):
    """DB có sẵn bảng user_sessions (ngoài Alembic) ⇒ upgrade không tạo lại/mất dữ liệu."""
    name, engine = migration_db
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE user_sessions (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                refresh_token_hash VARCHAR(128) NOT NULL UNIQUE,
                previous_token_hash VARCHAR(128) NULL,
                token_family_id VARCHAR(64) NOT NULL,
                device_name VARCHAR(255) NULL,
                user_agent VARCHAR(255) NULL,
                ip_address VARCHAR(64) NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_used_at DATETIME NULL,
                expires_at DATETIME NOT NULL,
                revoked_at DATETIME NULL,
                revoked_reason VARCHAR(64) NULL,
                CONSTRAINT fk_user_sessions_user FOREIGN KEY (user_id)
                    REFERENCES users (id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        conn.exec_driver_sql(
            "INSERT INTO user_sessions (user_id, refresh_token_hash, "
            "token_family_id, expires_at) VALUES (1, 'pre-existing', 'fam', "
            "'2030-01-01 00:00:00')"
        )

    result = _alembic(name, maria_config, "upgrade", "head")
    assert result.returncode == 0, result.stderr

    inspector = inspect(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM user_sessions").scalar() == 1
    indexes = {index["name"] for index in inspector.get_indexes("user_sessions")}
    assert "idx_user_sessions_expires" in indexes


def test_upgrade_fails_clearly_when_existing_table_missing_columns(
    maria_config, migration_db
):
    """Bảng user_sessions thiếu cột ⇒ migration PHẢI dừng, không tự ALTER."""
    name, engine = migration_db
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE user_sessions (
                id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                refresh_token_hash VARCHAR(128) NOT NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )

    result = _alembic(name, maria_config, "upgrade", "head")
    assert result.returncode != 0
    combined = (result.stderr or "") + (result.stdout or "")
    assert "THIẾU cột" in combined or "missing" in combined.lower()
    # Bảng cũ vẫn nguyên (không bị drop/alter)
    columns = {c["name"] for c in inspect(engine).get_columns("user_sessions")}
    assert columns == {"id", "user_id", "refresh_token_hash"}

