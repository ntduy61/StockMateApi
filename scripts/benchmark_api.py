"""Benchmark API local trên MariaDB test với dữ liệu giả lập (Phase 02D).

- Chỉ chạy với MariaDB test local (guard `tests/mariadb_guard.py`).
- Không gọi nguồn ngoài: mock `requests.get` của endpoint stocks.
- Đo query count (SQLAlchemy event), latency P50/P95, error rate, cache hit.
- Kết quả JSON ghi ra `--output`; không chứa credential.

Ví dụ:
    python scripts/benchmark_api.py --requests 20 --output ../STOCKMATE_2_PHASE_02D/EVIDENCE/benchmark_before.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parents[1]
TESTS_DIR = BASE_DIR / "tests"
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import mariadb_guard  # noqa: E402

SCHEMA_FILE = TESTS_DIR / "mariadb" / "schema.sql"

ALL_TABLES = (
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
    return statements


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200
        self.content = b"{}"

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


def fake_cafef_get(url, *args, **kwargs):
    if "StockMarketBoard" in url or "ajaxliveboard" in url:
        return FakeResponse({"Data": [{"Symbol": "AAA", "Gia": 11.0}], "Success": True})
    if "StockMarket" in url:
        return FakeResponse({"data": [{"Symbol": "AAA", "Gia": 11.0}]})
    if "Top10CP" in url:
        return FakeResponse({"Data": [{"Symbol": "AAA"}], "Success": True, "Message": ""})
    if "bandothitruong" in url:
        return FakeResponse({"Data": [{"Symbol": "AAA"}], "Success": True})
    if "ChiSoTaiChinh" in url:
        return FakeResponse({"Success": True, "Data": [{"Code": "ROE", "Value": 12.5}]})
    if "PriceRealTimeHeader" in url:
        return FakeResponse(
            {
                "Success": True,
                "Data": {
                    "Gia": 11.0,
                    "GiaThamChieu": 10.5,
                    "KhoiLuong": 1000,
                    "ThoiGian": "2026-12-12",
                    "MaSan": "HOSE",
                },
            }
        )
    if "PriceHistory" in url:
        return FakeResponse(
            [
                {
                    "Symbol": "AAA",
                    "TradeDate": "2026-12-10",
                    "OpenPrice": 10.0,
                    "HighPrice": 11.0,
                    "LowPrice": 9.5,
                    "ClosePrice": 10.5,
                    "Volume": 1000,
                }
            ]
        )
    return FakeResponse({"Success": True, "Data": []})


def _apply_schema(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql("SET FOREIGN_KEY_CHECKS=0")
        for table in ALL_TABLES:
            conn.exec_driver_sql(f"TRUNCATE TABLE `{table}`")
        conn.exec_driver_sql("SET FOREIGN_KEY_CHECKS=1")
    statements = split_sql(SCHEMA_FILE.read_text(encoding="utf-8"))
    with engine.begin() as conn:
        for statement in statements:
            conn.exec_driver_sql(statement)


def _seed(engine, *, stocks=100, price_days=260, news_count=800, transactions=500):
    from app.core.security import create_access_token

    with engine.begin() as conn:
        for index in range(stocks):
            symbol = f"B{index:03d}"
            conn.exec_driver_sql(
                "INSERT INTO stocks (symbol, name, exchange, current_price, "
                "reference_price, updated_at) VALUES (%s, %s, 'HOSE', %s, %s, NOW())",
                (symbol, f"Công ty {symbol}", 10000 + index, 10000 + index),
            )
            stock_id = int(
                conn.exec_driver_sql(
                    "SELECT id FROM stocks WHERE symbol=%s", (symbol,)
                ).scalar()
            )
            conn.exec_driver_sql(
                "INSERT INTO stock_prices (stock_id, trading_date, open_price, "
                "high_price, low_price, close_price, volume) "
                "SELECT %s, DATE_SUB('2026-12-12', INTERVAL n DAY), 10, 11, 9, 10.5, 1000 "
                "FROM (SELECT 1 n UNION SELECT 2 UNION SELECT 3 UNION SELECT 4 "
                "UNION SELECT 5 UNION SELECT 6 UNION SELECT 7 UNION SELECT 8 "
                "UNION SELECT 9 UNION SELECT 10) d",
                (stock_id,),
            )

        for index in range(news_count):
            conn.exec_driver_sql(
                "INSERT INTO news (category_id, stock_symbol, title, summary, "
                "published_at, created_at) VALUES (0, 'B001', %s, 'summary', "
                "DATE_SUB(NOW(), INTERVAL %s MINUTE), NOW())",
                (f"Tin {index}", index),
            )

        conn.exec_driver_sql(
            "INSERT INTO financial_metric_definitions (code, name, metric_number, unit) "
            "SELECT CONCAT('M', n), CONCAT('Metric ', n), n, '%%' "
            "FROM (SELECT 1 n UNION SELECT 2 UNION SELECT 3 UNION SELECT 4 "
            "UNION SELECT 5 UNION SELECT 6 UNION SELECT 7 UNION SELECT 8 "
            "UNION SELECT 9 UNION SELECT 10) d"
        )
        conn.exec_driver_sql(
            "INSERT INTO stock_financial_metrics "
            "(symbol, fiscal_year, fiscal_quarter, period_type, data_time, "
            "metric_code, metric_value, source) "
            "SELECT s.symbol, 2025, q.n, 'QUY', NOW(), CONCAT('M', m.n), "
            "100 + m.n, 'CAFEF' "
            "FROM stocks s "
            "JOIN (SELECT 1 n UNION SELECT 2 UNION SELECT 3 UNION SELECT 4) q "
            "JOIN (SELECT 1 n UNION SELECT 2 UNION SELECT 3 UNION SELECT 4 "
            "UNION SELECT 5 UNION SELECT 6 UNION SELECT 7 UNION SELECT 8 "
            "UNION SELECT 9 UNION SELECT 10) m"
        )

        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash, role, is_active) "
            "VALUES ('bench_user', 'bench@example.com', 'x', 'user', 1)"
        )
        user_id = int(
            conn.exec_driver_sql(
                "SELECT id FROM users WHERE username='bench_user'"
            ).scalar()
        )
        conn.exec_driver_sql(
            "INSERT INTO investment_portfolios (user_id, name) VALUES (%s, 'Bench')",
            (user_id,),
        )
        portfolio_id = int(
            conn.exec_driver_sql(
                "SELECT id FROM investment_portfolios WHERE user_id=%s", (user_id,)
            ).scalar()
        )
        conn.exec_driver_sql(
            "INSERT INTO investment_fee_settings (portfolio_id) VALUES (%s)",
            (portfolio_id,),
        )
        for index in range(transactions):
            conn.exec_driver_sql(
                "INSERT INTO investment_transactions "
                "(portfolio_id, symbol, transaction_type, quantity, price, fee, tax, "
                "transaction_date) VALUES (%s, 'B001', 'BUY', 10, 10000, 100, 0, "
                "DATE_SUB('2026-12-12', INTERVAL %s DAY))",
                (portfolio_id, index),
            )
        user = conn.exec_driver_sql(
            "SELECT * FROM users WHERE id=%s", (user_id,)
        ).mappings().first()
    token = create_access_token(SimpleNamespace(**dict(user)))
    return user_id, portfolio_id, token


def _build_client(engine):
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from app.core.cache import reset_cache
    from app.db.database import get_db
    from app.main import app

    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_get_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    reset_cache()
    return TestClient(app), factory


def _measure(client, path, *, headers=None, requests_count=20, warmup=3):
    latencies: list[float] = []
    errors = 0
    status_code = None

    for _ in range(warmup):
        client.get(path, headers=headers)

    for _ in range(requests_count):
        started = time.perf_counter()
        response = client.get(path, headers=headers)
        latencies.append((time.perf_counter() - started) * 1000)
        status_code = response.status_code
        if response.status_code >= 400:
            errors += 1

    ordered = sorted(latencies)
    p50 = statistics.median(ordered) if ordered else 0
    index95 = min(int(len(ordered) * 0.95), len(ordered) - 1) if ordered else 0
    return {
        "status_code": status_code,
        "requests": requests_count,
        "avg_ms": round(sum(ordered) / len(ordered), 3) if ordered else 0,
        "p50_ms": round(p50, 3),
        "p95_ms": round(ordered[index95], 3) if ordered else 0,
        "error_rate": round(errors / max(len(ordered), 1), 4),
    }


def _query_count(client, factory, path, *, headers=None):
    from sqlalchemy import event

    count = {"n": 0}
    engine = factory.kw["bind"]

    def before_execute(conn, cursor, statement, parameters, context, executemany):
        count["n"] += 1

    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        response = client.get(path, headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
    return count["n"], response.status_code


def run_benchmark(*, requests_count: int = 20, cache_enabled: bool = False):
    config = mariadb_guard.load_config(required=True)
    from sqlalchemy import create_engine

    from app.core.cache import reset_cache
    from app.core.config import get_settings
    from app.core.db_safety import validate_database_config

    # Guard dùng chung: benchmark chỉ chạy trên DB test loopback.
    validate_database_config(
        app_env="testing",
        host=config.host,
        port=config.port,
        database=config.database,
        user=config.user,
        password=config.password,
    )

    engine = create_engine(config.url, pool_pre_ping=True)
    with engine.connect() as conn:
        current = conn.exec_driver_sql("SELECT DATABASE()").scalar()
        assert current == config.database, current
        version = conn.exec_driver_sql("SELECT VERSION()").scalar()

    _apply_schema(engine)
    _user_id, portfolio_id, token = _seed(engine)
    client, factory = _build_client(engine)

    settings = get_settings()
    object.__setattr__(settings, "CACHE_ENABLED", bool(cache_enabled))
    reset_cache()

    headers = {"Authorization": f"Bearer {token}"}
    endpoints = [
        ("stock_list", "/api/stocks?page=1&page_size=50", None),
        ("stock_detail", "/api/stocks/B001", None),
        ("stock_prices", "/api/stocks/B001/prices?page=1&page_size=100", None),
        (
            "financial_indicators",
            "/api/stocks/B001/financial_indicators?pageSize=10",
            None,
        ),
        ("news_list", "/api/news?category_id=0&page=1&page_size=20", None),
        ("stock_filter_metrics", "/api/stock-filters/metrics", None),
        ("portfolio_summary", f"/api/portfolio/{portfolio_id}/summary", headers),
        (
            "portfolio_transactions",
            f"/api/portfolio/{portfolio_id}/transactions?limit=10&offset=0",
            headers,
        ),
        ("market_overview", "/api/StockMarket", None),
        ("market_board", "/api/StockMarketBoard?floorcode=11", None),
        ("market_top10", "/api/stocks_top10?center_id=HOSE&type=UP", None),
        ("market_map", "/api/stocks_market_map?type=1&category=0&center_id=1", None),
        ("realtime", "/api/stocks/B001/realtime", None),
        ("financial_index", "/api/stocks/B001/financial_index", None),
    ]

    results = []
    with patch("app.api.v1.endpoints.stocks.requests.get", fake_cafef_get):
        for name, path, req_headers in endpoints:
            qcount, _qstatus = _query_count(
                client, factory, path, headers=req_headers
            )
            stats = _measure(
                client, path, headers=req_headers, requests_count=requests_count
            )
            stats.update(
                {
                    "endpoint": path,
                    "name": name,
                    "query_count": qcount,
                    "cache_enabled": cache_enabled,
                }
            )
            results.append(stats)

    app = client.app
    app.dependency_overrides.clear()
    from app.core.cache import get_cache

    cache_stats = get_cache().stats()
    engine.dispose()

    return {
        "environment": {
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "mariadb": version,
            "database": config.database,
            "cache_enabled": cache_enabled,
            "cache_stats": cache_stats.as_dict(),
            "cache_hit_ratio": cache_stats.hit_ratio,
            "concurrency": 1,
            "dataset": {
                "stocks": 100,
                "prices_per_stock": 10,
                "news": 800,
                "transactions": 500,
            },
            "note": "Số liệu local Windows — KHÔNG đại diện VPS production.",
        },
        "results": results,
    }


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("stockmate.access").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=20)
    parser.add_argument("--cache", action="store_true")
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    payload = run_benchmark(
        requests_count=max(1, args.requests), cache_enabled=args.cache
    )
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

