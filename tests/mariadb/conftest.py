"""Fixture integration test MariaDB (Phase 02C).

Chỉ hoạt động khi ``STOCKMATE_MARIADB_TEST=1`` (hoặc có ``.env.test``).
Mọi kết nối đi qua ``tests/mariadb_guard.py`` (fail-safe: loopback + DB prefix test).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import mariadb_guard  # noqa: E402

SCHEMA_FILE = Path(__file__).with_name("schema.sql")

#: Thứ tự truncate (tắt FK checks nên chỉ cần đủ danh sách).
ALL_TABLES = (
    "admin_audit_logs",
    # ADMIN05B (Data Sync Management) — job engine, lịch, nguồn, worker, chất lượng.
    "sync_job_logs",
    "sync_job_items",
    "sync_jobs",
    "sync_schedules",
    "data_source_priorities",
    "data_source_capabilities",
    "data_sources",
    "sync_workers",
    "data_quality_issues",
    # ADMIN05C — khóa scheduler/worker dùng chung.
    "sync_control_locks",
    # ADMIN05A — bảng collector + hàng đợi thông báo bền vững.
    "collector_heartbeats",
    "collector_sync_results",
    "collector_jobs",
    "collector_request_nonces",
    "collector_credentials",
    "news_notify_queue",
    "user_session_token_history",
    "user_sessions",
    "stock_event_details",
    "stock_events",
    "financial_report_raw_cache",
    "watchlist_price_alert_logs",
    "news_push_logs",
    "push_devices",
    "notifications",
    "notification_settings",
    "price_alerts",
    "investment_transactions",
    "investment_fee_settings",
    "investment_portfolios",
    "watchlists",
    "user_audit_locks",
    "stock_financial_metrics",
    "stock_financial_reports",
    "financial_metric_definitions",
    "news_attachments",
    "news",
    "news_categories",
    "stock_prices",
    "stock_financials",
    "stock_valuations",
    "sync_logs",
    "broker_fee_presets",
    "stocks",
    "users",
)


def split_sql(sql: str) -> list[str]:
    """Tách file DDL thành các câu lệnh (schema test không có procedure/trigger)."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        buffer.append(line)
        if stripped.endswith(";"):
            statement = "\n".join(buffer).strip().rstrip(";").strip()
            if statement:
                statements.append(statement)
            buffer = []
    remainder = "\n".join(buffer).strip().rstrip(";").strip()
    if remainder:
        statements.append(remainder)
    return statements


@pytest.fixture(scope="session")
def maria_config() -> mariadb_guard.MariaTestConfig:
    config = mariadb_guard.load_config()
    if config is None:
        pytest.skip(
            "MariaDB integration test NOT RUN: chưa bật STOCKMATE_MARIADB_TEST=1 "
            "và không có .env.test (xem .env.test.example)."
        )
    return config


@pytest.fixture(scope="session")
def maria_engine(maria_config):
    from sqlalchemy import create_engine

    from app.core.db_safety import validate_database_config

    # R01.4: guard dùng chung trước khi tạo engine integration test.
    validate_database_config(
        app_env="testing",
        host=maria_config.host,
        port=maria_config.port,
        database=maria_config.database,
        user=maria_config.user,
        password=maria_config.password,
    )

    engine = create_engine(
        maria_config.url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
    )
    # Fail-safe: xác minh database thật sự trước khi tạo schema/ghi dữ liệu.
    with engine.connect() as conn:
        current = conn.exec_driver_sql("SELECT DATABASE()").scalar()
        assert current == maria_config.database, (
            f"Kết nối MariaDB trỏ {current!r}, mong đợi {maria_config.database!r}"
        )
        version = conn.exec_driver_sql("SELECT VERSION()").scalar()
        print(f"\n[MariaDB test] server={version} db={current}")

    statements = split_sql(SCHEMA_FILE.read_text(encoding="utf-8"))
    with engine.begin() as conn:
        for statement in statements:
            conn.exec_driver_sql(statement)

    yield engine
    engine.dispose()


@pytest.fixture()
def maria_session_factory(maria_engine):
    from sqlalchemy.orm import sessionmaker

    return sessionmaker(bind=maria_engine, autoflush=False, autocommit=False)


@pytest.fixture()
def clean_db(maria_engine):
    """Xoá dữ liệu các bảng test; giữ schema."""
    with maria_engine.begin() as conn:
        conn.exec_driver_sql("SET FOREIGN_KEY_CHECKS=0")
        for table in ALL_TABLES:
            conn.exec_driver_sql(f"TRUNCATE TABLE `{table}`")
        conn.exec_driver_sql("SET FOREIGN_KEY_CHECKS=1")
    return True


@pytest.fixture()
def seed_stocks(clean_db, maria_engine):
    """Dữ liệu cổ phiếu dùng chung.

    Phase 02D: `stocks.current_price` / `reference_price` là **VNĐ** (theo
    Financial Data Dictionary), không phải nghìn VNĐ. `stock_prices.close_price`
    mới là nghìn VNĐ. Fixture Phase 02C dùng 11.00 (nghìn) là sai đơn vị.
    """
    rows = [
        ("AAA", "Công ty AAA", "HOSE", 10500.00, 11000.00, 4.7619),
        ("BBB", "Công ty BBB", "HNX", 20000.00, 20500.00, 2.5000),
        ("CCC", "Công ty CCC", "UPCOM", 5000.00, None, None),
    ]
    with maria_engine.begin() as conn:
        for symbol, name, exchange, ref, current, change in rows:
            conn.exec_driver_sql(
                "INSERT INTO stocks (symbol, name, exchange, reference_price, "
                "current_price, change_percent) VALUES (%s, %s, %s, %s, %s, %s)",
                (symbol, name, exchange, ref, current, change),
            )
    return True


@pytest.fixture()
def maria_sessions(seed_stocks, maria_session_factory):
    """Session SQLAlchemy trỏ MariaDB test (dữ liệu sạch + seed stocks)."""
    session = maria_session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def api_client_maria(maria_session_factory):
    """TestClient dùng MariaDB test thật (không SQLite)."""
    from fastapi.testclient import TestClient

    from app.core.cache import reset_cache
    from app.core.pdf_delivery import reset_pdf_limiter
    from app.core.rate_limit import reset_limiter_singleton
    from app.db.database import get_db
    from app.main import app

    reset_limiter_singleton()
    reset_pdf_limiter()
    reset_cache()

    def override_get_db():
        db = maria_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as client:
            yield client, maria_session_factory
    finally:
        app.dependency_overrides.clear()
        reset_limiter_singleton()
        reset_pdf_limiter()
        reset_cache()
