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
        price_source_at TEXT,
        price_fetched_at TEXT,
        price_updated_at TEXT,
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
    CREATE TABLE IF NOT EXISTS news (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        category_id INTEGER,
        stock_symbol TEXT,
        title TEXT,
        summary TEXT,
        content TEXT,
        source TEXT,
        source_url TEXT,
        source_url_hash TEXT,
        source_name TEXT,
        published_at TEXT,
        thumbnail_url TEXT,
        content_type TEXT,
        cafef_news_type INTEGER,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # ADMIN04: danh mục tin + tệp đính kèm (chỉ phục vụ test SQLite offline).
    """
    CREATE TABLE IF NOT EXISTS news_categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        slug TEXT UNIQUE,
        description TEXT,
        is_active INTEGER DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        news_id INTEGER NOT NULL,
        file_name TEXT,
        file_url TEXT,
        file_type TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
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
        notification_id INTEGER,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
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
    """
    CREATE TABLE IF NOT EXISTS admin_audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        admin_user_id INTEGER,
        admin_username TEXT,
        action TEXT NOT NULL,
        target_user_id INTEGER,
        target_username TEXT,
        details TEXT,
        ip_address TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # ADMIN03: bảng chỉ tiêu tài chính + danh mục định nghĩa (chỉ phục vụ test
    # SQLite offline; MariaDB thật dùng schema production hiện có).
    """
    CREATE TABLE IF NOT EXISTS stock_financial_metrics (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        fiscal_year INTEGER NOT NULL,
        fiscal_quarter INTEGER NOT NULL,
        period_type TEXT,
        data_time TEXT,
        metric_code TEXT NOT NULL,
        metric_value REAL,
        source TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS financial_metric_definitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        metric_number INTEGER DEFAULT 0,
        unit TEXT,
        is_active INTEGER DEFAULT 1,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # ADMIN05A: bảng collector + hàng đợi thông báo bền vững (SQLite offline).
    """
    CREATE TABLE IF NOT EXISTS collector_credentials (
        collector_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        revoked_at TEXT,
        last_seen_at TEXT,
        last_ip TEXT,
        notes TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS collector_request_nonces (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        collector_id TEXT NOT NULL,
        nonce TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        expires_at TEXT NOT NULL,
        UNIQUE (collector_id, nonce)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS collector_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_type TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued',
        collector_id TEXT,
        lease_token TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        priority INTEGER NOT NULL DEFAULT 100,
        progress_current INTEGER NOT NULL DEFAULT 0,
        progress_total INTEGER NOT NULL DEFAULT 0,
        progress_message TEXT,
        progress_updated_at TEXT,
        payload TEXT,
        lease_expires_at TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT,
        started_at TEXT,
        finished_at TEXT,
        result TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS collector_sync_results (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER,
        collector_id TEXT NOT NULL,
        job_type TEXT NOT NULL,
        status TEXT NOT NULL,
        records_affected INTEGER NOT NULL DEFAULT 0,
        failed INTEGER NOT NULL DEFAULT 0,
        duration_ms INTEGER,
        message TEXT,
        details TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS collector_heartbeats (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        collector_id TEXT NOT NULL,
        collected_at TEXT DEFAULT CURRENT_TIMESTAMP,
        queue_pending INTEGER NOT NULL DEFAULT 0,
        queue_bytes INTEGER NOT NULL DEFAULT 0,
        queue_dead INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        version TEXT,
        hostname TEXT,
        uptime_seconds INTEGER,
        cpu_percent REAL,
        memory_percent REAL,
        mem_used_bytes INTEGER,
        mem_total_bytes INTEGER,
        disk_percent REAL,
        disk_free_bytes INTEGER,
        disk_total_bytes INTEGER,
        load_avg_1m REAL
    )
    """,
    # ADMIN05B: lịch tác vụ đồng bộ + dữ liệu sự kiện (SQLite offline).
    """
    CREATE TABLE IF NOT EXISTS collector_task_schedules (
        task_name TEXT PRIMARY KEY,
        enabled INTEGER NOT NULL DEFAULT 1,
        interval_minutes INTEGER NOT NULL DEFAULT 60,
        priority INTEGER NOT NULL DEFAULT 50,
        window_start TEXT,
        window_end TEXT,
        business_days_only INTEGER NOT NULL DEFAULT 0,
        symbol_limit INTEGER,
        batch_size INTEGER,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_by TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        event_datetime TEXT,
        event_type TEXT,
        source TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_event_details (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        content TEXT,
        sort_order INTEGER DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS news_notify_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        news_id INTEGER NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_retry_at TEXT,
        last_error TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT
    )
    """,
    # ADMIN05B (Data Sync Management): job engine, lịch, nguồn, worker, chất lượng.
    """
    CREATE TABLE IF NOT EXISTS sync_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_type TEXT NOT NULL,
        source_code TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        scope_type TEXT NOT NULL DEFAULT 'all',
        scope_value TEXT,
        params TEXT,
        active_dedupe_key TEXT UNIQUE,
        priority INTEGER NOT NULL DEFAULT 100,
        created_by INTEGER,
        created_by_username TEXT,
        schedule_id INTEGER,
        parent_job_id INTEGER,
        total_items INTEGER NOT NULL DEFAULT 0,
        processed_items INTEGER NOT NULL DEFAULT 0,
        success_items INTEGER NOT NULL DEFAULT 0,
        failed_items INTEGER NOT NULL DEFAULT 0,
        skipped_items INTEGER NOT NULL DEFAULT 0,
        records_updated INTEGER NOT NULL DEFAULT 0,
        progress_percent REAL NOT NULL DEFAULT 0,
        progress_message TEXT,
        checkpoint TEXT,
        retry_count INTEGER NOT NULL DEFAULT 0,
        max_retries INTEGER NOT NULL DEFAULT 2,
        worker_id TEXT,
        lease_token TEXT,
        lease_expires_at TEXT,
        heartbeat_at TEXT,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        error_message TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        started_at TEXT,
        finished_at TEXT,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_job_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL,
        item_key TEXT NOT NULL,
        symbol TEXT,
        status TEXT NOT NULL DEFAULT 'PENDING',
        attempts INTEGER NOT NULL DEFAULT 0,
        records_updated INTEGER NOT NULL DEFAULT 0,
        source_code TEXT,
        message TEXT,
        error_detail TEXT,
        started_at TEXT,
        finished_at TEXT,
        last_heartbeat_at TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT,
        UNIQUE (job_id, item_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_job_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id INTEGER NOT NULL,
        level TEXT NOT NULL DEFAULT 'INFO',
        message TEXT NOT NULL,
        detail TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        job_type TEXT NOT NULL,
        source_code TEXT NOT NULL,
        scope_type TEXT NOT NULL DEFAULT 'all',
        scope_value TEXT,
        params TEXT,
        cron_expression TEXT NOT NULL,
        timezone TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
        enabled INTEGER NOT NULL DEFAULT 1,
        priority INTEGER NOT NULL DEFAULT 100,
        last_run_at TEXT,
        last_job_id INTEGER,
        last_status TEXT,
        last_error TEXT,
        next_run_at TEXT,
        created_by INTEGER,
        created_by_username TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS data_sources (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'NOT_CONFIGURED',
        enabled INTEGER NOT NULL DEFAULT 0,
        priority INTEGER NOT NULL DEFAULT 100,
        rate_limit_per_minute INTEGER NOT NULL DEFAULT 60,
        timeout_seconds INTEGER NOT NULL DEFAULT 15,
        retry_count INTEGER NOT NULL DEFAULT 2,
        delay_ms INTEGER NOT NULL DEFAULT 200,
        credential_env TEXT,
        notes TEXT,
        last_checked_at TEXT,
        last_success_at TEXT,
        last_error_at TEXT,
        last_error TEXT,
        last_test_status TEXT,
        response_time_ms INTEGER,
        total_requests INTEGER NOT NULL DEFAULT 0,
        failed_requests INTEGER NOT NULL DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS data_source_capabilities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id INTEGER NOT NULL,
        capability TEXT NOT NULL,
        supported INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'NOT_IMPLEMENTED',
        notes TEXT,
        UNIQUE (source_id, capability)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS data_source_priorities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        capability TEXT NOT NULL,
        source_id INTEGER NOT NULL,
        priority INTEGER NOT NULL DEFAULT 100,
        is_fallback INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 1,
        UNIQUE (capability, source_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_workers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        worker_id TEXT NOT NULL UNIQUE,
        name TEXT,
        version TEXT,
        status TEXT NOT NULL DEFAULT 'OFFLINE',
        enabled INTEGER NOT NULL DEFAULT 1,
        hostname TEXT,
        transport TEXT NOT NULL DEFAULT 'db',
        platform TEXT,
        capabilities TEXT,
        max_concurrent_jobs INTEGER NOT NULL DEFAULT 1,
        current_job_id INTEGER,
        last_heartbeat_at TEXT,
        started_at TEXT,
        last_error TEXT,
        last_error_at TEXT,
        cpu_percent REAL,
        memory_percent REAL,
        mem_used_bytes INTEGER,
        mem_total_bytes INTEGER,
        disk_percent REAL,
        disk_free_bytes INTEGER,
        disk_total_bytes INTEGER,
        load_avg_1m REAL,
        outbox_pending INTEGER NOT NULL DEFAULT 0,
        outbox_bytes INTEGER NOT NULL DEFAULT 0,
        outbox_dead INTEGER NOT NULL DEFAULT 0,
        total_jobs INTEGER NOT NULL DEFAULT 0,
        success_jobs INTEGER NOT NULL DEFAULT 0,
        failed_jobs INTEGER NOT NULL DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS data_quality_issues (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        check_code TEXT NOT NULL,
        severity TEXT NOT NULL DEFAULT 'MEDIUM',
        symbol TEXT,
        source_code TEXT,
        message TEXT NOT NULL,
        details TEXT,
        fingerprint TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'OPEN',
        check_run_id TEXT,
        detected_at TEXT DEFAULT CURRENT_TIMESTAMP,
        last_seen_at TEXT,
        resolved_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_control_locks (
        name TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        acquired_at TEXT DEFAULT CURRENT_TIMESTAMP,
        expires_at TEXT NOT NULL,
        notes TEXT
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

