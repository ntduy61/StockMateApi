"""Tạo database SQLite in-memory để test tích hợp offline (Phase 02B).

Không có MariaDB cục bộ ⇒ dùng SQLite mô phỏng schema tối thiểu của các bảng
liên quan auth/account/IDOR. Đăng ký hàm ``NOW()`` (UDF) để các câu SQL dùng
``NOW()`` của MariaDB chạy được trên SQLite.

Lưu ý: đây KHÔNG phải môi trường kiểm thử MariaDB thật — migration thật vẫn
``BLOCKED``. Mục tiêu là test logic xác thực/phân quyền/xóa tài khoản.
"""

from __future__ import annotations

import datetime as _dt

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

_DDL = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        full_name TEXT,
        role TEXT DEFAULT 'user',
        is_active INTEGER DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        last_login_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        refresh_token_hash TEXT UNIQUE NOT NULL,
        previous_token_hash TEXT,
        token_family_id TEXT,
        device_name TEXT,
        user_agent TEXT,
        ip_address TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        last_used_at TEXT,
        expires_at TEXT,
        revoked_at TEXT,
        revoked_reason TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_session_token_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        token_hash TEXT UNIQUE NOT NULL,
        replaced_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stocks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT UNIQUE NOT NULL,
        name TEXT,
        exchange TEXT,
        industry TEXT,
        company_type TEXT,
        reference_price REAL,
        current_price REAL,
        change_percent REAL,
        status TEXT DEFAULT 'active',
        listed_date TEXT,
        website TEXT,
        url_logo TEXT,
        description TEXT,
        icb_code1 TEXT, icb_name1 TEXT,
        icb_code2 TEXT, icb_name2 TEXT,
        icb_code3 TEXT, icb_name3 TEXT,
        icb_code4 TEXT, icb_name4 TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS watchlists (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        stock_id INTEGER NOT NULL,
        note TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (user_id, stock_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_financials (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_id INTEGER NOT NULL,
        period_end TEXT NOT NULL,
        period_type TEXT NOT NULL,
        fiscal_quarter TEXT,
        fiscal_quarter_txt TEXT,
        revenue REAL, operating_profit REAL, net_profit REAL,
        equity REAL, total_assets REAL, total_debt REAL,
        eps REAL, roe REAL, roa REAL, roic REAL,
        source TEXT,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_valuations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_id INTEGER NOT NULL,
        valuation_date TEXT NOT NULL,
        period_type TEXT DEFAULT 'quarter',
        fiscal_quarter TEXT,
        fiscal_quarter_txt TEXT,
        market_cap REAL, pe REAL, pb REAL, ps REAL,
        source TEXT,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_prices (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        stock_id INTEGER NOT NULL,
        trading_date TEXT NOT NULL,
        open_price REAL, high_price REAL, low_price REAL,
        close_price REAL NOT NULL,
        adjusted_close REAL,
        volume INTEGER DEFAULT 0,
        value_traded REAL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_name TEXT NOT NULL,
        symbol TEXT,
        started_at TEXT DEFAULT CURRENT_TIMESTAMP,
        finished_at TEXT,
        status TEXT DEFAULT 'running',
        records_affected INTEGER DEFAULT 0,
        error_message TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS notification_settings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        news_notification INTEGER DEFAULT 1,
        price_notification INTEGER DEFAULT 1,
        watchlist_notification INTEGER DEFAULT 1,
        system_notification INTEGER DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        alert_id INTEGER,
        symbol TEXT,
        notification_type TEXT,
        title TEXT,
        message TEXT,
        current_price REAL,
        target_price REAL,
        is_read INTEGER DEFAULT 0,
        push_status TEXT,
        push_sent_at TEXT,
        push_attempts INTEGER DEFAULT 0,
        push_next_retry_at TEXT,
        push_ticket_id TEXT,
        push_receipt_status TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS price_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        symbol TEXT NOT NULL,
        target_price REAL,
        direction TEXT NOT NULL DEFAULT 'DOWN',
        is_enabled INTEGER DEFAULT 1,
        is_triggered INTEGER DEFAULT 0,
        last_checked_price REAL,
        triggered_at TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS push_devices (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        expo_push_token TEXT UNIQUE,
        platform TEXT,
        device_name TEXT,
        is_active INTEGER DEFAULT 1,
        last_ticket_id TEXT,
        last_seen_at TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_push_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        news_id INTEGER,
        pushed_at TEXT DEFAULT CURRENT_TIMESTAMP,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER DEFAULT 0,
        next_retry_at TEXT,
        ticket_id TEXT,
        receipt_status TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS watchlist_price_alert_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        stock_id INTEGER,
        symbol TEXT,
        trading_date TEXT,
        reference_price REAL,
        current_price REAL,
        change_percent REAL,
        direction TEXT,
        threshold_level REAL,
        notification_id INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS investment_portfolios (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        name TEXT,
        description TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS investment_transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        portfolio_id INTEGER NOT NULL,
        symbol TEXT,
        transaction_type TEXT,
        quantity REAL,
        price REAL,
        fee REAL DEFAULT 0,
        tax REAL DEFAULT 0,
        transaction_date TEXT,
        note TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS investment_fee_settings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        portfolio_id INTEGER UNIQUE NOT NULL,
        buy_fee_rate REAL DEFAULT 0,
        sell_fee_rate REAL DEFAULT 0,
        sell_tax_rate REAL DEFAULT 0,
        custody_fee REAL DEFAULT 0,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


def _now_udf() -> str:
    return _dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def create_sqlite_engine():
    """Tạo engine SQLite in-memory đã có schema tối thiểu + UDF ``NOW()``."""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _register_functions(dbapi_connection, _record):  # noqa: ANN001
        dbapi_connection.create_function("NOW", 0, _now_udf)

    with engine.begin() as conn:
        for ddl in _DDL:
            conn.exec_driver_sql(ddl)

    return engine


def create_session_factory(engine):
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


__all__ = ["create_session_factory", "create_sqlite_engine"]

