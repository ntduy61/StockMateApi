#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Seed dữ liệu fixture cho backend test runtime của Phase 03.1.

Mục đích: backend test cần dữ liệu cổ phiếu (MWG/FPT/HPG/VCB/HDB), giá,
chỉ tiêu tài chính và tin tức để kiểm thử Android UI. Database test local
hiện tại (``stockmate_test``) chỉ có dữ liệu rác của integration test.

Nguyên tắc an toàn:
- Chỉ chấp nhận host loopback.
- Tên database **bắt buộc** bắt đầu bằng ``stockmate_test``.
- Chỉ đọc `.env.test` (gitignored); không đọc `.env` production.
- Không in mật khẩu.
- Không DROP database khác; chỉ CREATE/INSERT trong database test đích.

Ví dụ:

    python scripts/seed_phase031_runtime.py --database stockmate_test_runtime
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pymysql

try:  # pragma: no cover - phụ thuộc môi trường Windows
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

BASE_DIR = Path(__file__).resolve().parents[1]
ENV_TEST_FILE = BASE_DIR / ".env.test"
SCHEMA_FILE = BASE_DIR / "tests" / "mariadb" / "schema.sql"

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

#: Giá hiện tại (VNĐ) — fixture Phase 03.1, dùng để đối chiếu UI/API.
STOCK_FIXTURES = [
    # symbol, name, exchange, industry, ref, current, change_percent
    ("MWG", "Công ty CP Đầu tư Thế Giới Di Động", "HOSE", "Bán lẻ", 69400, 69400, 0.58),
    ("FPT", "Công ty CP FPT", "HOSE", "Công nghệ", 120000, 120000, 1.27),
    ("HPG", "Công ty CP Tập đoàn Hòa Phát", "HOSE", "Thép", 27000, 27000, -0.74),
    ("VCB", "Ngân hàng TMCP Ngoại thương Việt Nam", "HOSE", "Ngân hàng", 60000, 60000, 0.34),
    ("HDB", "Ngân hàng TMCP Phát triển TP.HCM", "HOSE", "Ngân hàng", 20800, 20800, 0.73),
    ("SSI", "Công ty CP Chứng khoán SSI", "HOSE", "Chứng khoán", 34000, 34000, -0.29),
    ("VNM", "Công ty CP Sữa Việt Nam", "HOSE", "Thực phẩm", 62000, 62000, 0.16),
    ("PVS", "Tổng CTCP Dịch vụ Kỹ thuật Dầu khí", "HNX", "Dầu khí", 24000, 24000, 1.05),
]

#: (eps, roe, roa, net_profit)
FINANCIAL_FIXTURES = {
    "MWG": (1250, 18.5, 7.2, 3_200_000_000_000),
    "FPT": (4650, 24.1, 12.4, 8_900_000_000_000),
    "HPG": (980, 11.2, 6.1, 5_600_000_000_000),
    "VCB": (5200, 17.8, 1.5, 26_000_000_000_000),
    "HDB": (3100, 16.4, 1.7, 9_100_000_000_000),
    "SSI": (1850, 9.6, 3.4, 2_800_000_000_000),
    "VNM": (4100, 19.2, 13.1, 8_500_000_000_000),
    "PVS": (1200, 7.8, 3.9, 1_100_000_000_000),
}

#: (pe, pb, market_cap)
VALUATION_FIXTURES = {
    "MWG": (15.6, 2.8, 50_700_000_000_000),
    "FPT": (25.8, 6.4, 176_000_000_000_000),
    "HPG": (27.5, 1.4, 173_000_000_000_000),
    "VCB": (11.5, 2.3, 321_000_000_000_000),
    "HDB": (6.7, 1.1, 74_000_000_000_000),
    "SSI": (18.4, 1.7, 66_000_000_000_000),
    "VNM": (15.1, 2.9, 129_000_000_000_000),
    "PVS": (20.0, 1.1, 16_000_000_000_000),
}

#: code, name, order, unit
METRIC_DEFINITIONS = [
    ("PE", "P/E", 1, "lần"),
    ("PB", "P/B", 2, "lần"),
    ("EPS", "EPS", 3, "đồng"),
    ("ROE", "ROE", 4, "%"),
    ("ROA", "ROA", 5, "%"),
    ("REVENUE_GROWTH", "Tăng trưởng doanh thu", 6, "%"),
    ("NET_PROFIT_GROWTH", "Tăng trưởng lợi nhuận", 7, "%"),
    ("DEBT_TO_EQUITY", "Nợ/Vốn chủ sở hữu", 8, "lần"),
    ("CURRENT_RATIO", "Thanh toán hiện hành", 9, "lần"),
    ("NET_PROFIT_MARGIN", "Biên lợi nhuận ròng", 10, "%"),
]


def _load_env_test() -> dict[str, str]:
    if not ENV_TEST_FILE.exists():
        raise SystemExit("Thiếu StockMateApi/.env.test (xem .env.test.example).")
    values: dict[str, str] = {}
    for line in ENV_TEST_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _validate(database: str) -> None:
    if not database.startswith("stockmate_test"):
        raise SystemExit(
            f"TỪ CHỐI: database={database!r} phải bắt đầu bằng 'stockmate_test'."
        )


def _split_sql(sql: str) -> list[str]:
    """Tách file DDL test thành từng câu lệnh (giống tests/mariadb/conftest.py)."""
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


def _connect(values: dict[str, str], database: str | None):
    host = values.get("STOCKMATE_TEST_DB_HOST", "127.0.0.1")
    port = int(values.get("STOCKMATE_TEST_DB_PORT", "3306"))
    user = values["STOCKMATE_TEST_DB_USER"]
    password = values["STOCKMATE_TEST_DB_PASSWORD"]

    # R01.4: dùng guard dùng chung thay vì so khớp chuỗi thủ công.
    from app.core.db_safety import classify_host, validate_database_config

    if classify_host(host) != "loopback":
        raise SystemExit(f"TỪ CHỐI: host={host!r} không phải loopback.")
    if database:
        validate_database_config(
            app_env="testing",
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
        )

    return pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        autocommit=False,
    )


def ensure_database(values: dict[str, str], database: str) -> None:
    admin = _connect(values, None)
    try:
        with admin.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{database}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        admin.commit()
    finally:
        admin.close()


def apply_schema(conn) -> int:
    statements = _split_sql(SCHEMA_FILE.read_text(encoding="utf-8"))
    with conn.cursor() as cur:
        for statement in statements:
            cur.execute(statement)
    conn.commit()
    return len(statements)


def _trading_days(count: int) -> list[date]:
    days: list[date] = []
    cursor = date.today()
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


def seed(conn) -> dict[str, int]:
    stats: dict[str, int] = {}
    period_end = date(2025, 12, 31)

    with conn.cursor() as cur:
        # ------------------------------------------------ danh mục phí môi giới
        cur.execute("SELECT COUNT(*) FROM broker_fee_presets")
        if cur.fetchone()[0] == 0:
            presets = [
                ("SSI", "SSI", "Tiêu chuẩn", "0.0030", "0.0030", "0.0010", "0", 1, 1),
                ("VPS", "VPS", "Tiêu chuẩn", "0.0025", "0.0025", "0.0010", "0", 2, 2),
                ("TCBS", "TCBS", "Tiêu chuẩn", "0.0015", "0.0015", "0.0010", "0", 3, 3),
                ("VNDIRECT", "VNDIRECT", "Tiêu chuẩn", "0.0020", "0.0020", "0.0010", "0", 4, 4),
            ]
            cur.executemany(
                "INSERT INTO broker_fee_presets (broker_code, broker_name, package_name, "
                "buy_fee_rate, sell_fee_rate, sell_tax_rate, custody_fee, is_active, "
                "sort_order) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                presets,
            )
            stats["broker_fee_presets"] = len(presets)

        # ------------------------------------------- định nghĩa chỉ tiêu lọc
        cur.executemany(
            "INSERT INTO financial_metric_definitions (code, name, metric_number, unit, "
            "is_active) VALUES (%s, %s, %s, %s, 1) "
            "ON DUPLICATE KEY UPDATE name = VALUES(name), "
            "metric_number = VALUES(metric_number), unit = VALUES(unit), is_active = 1",
            METRIC_DEFINITIONS,
        )
        stats["financial_metric_definitions"] = len(METRIC_DEFINITIONS)

        # ---------------------------------------------------------- cổ phiếu
        for symbol, name, exchange, industry, ref, current, change in STOCK_FIXTURES:
            cur.execute(
                "INSERT INTO stocks (symbol, name, exchange, industry, reference_price, "
                "current_price, change_percent, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, 'active') "
                "ON DUPLICATE KEY UPDATE name = VALUES(name), exchange = VALUES(exchange), "
                "industry = VALUES(industry), reference_price = VALUES(reference_price), "
                "current_price = VALUES(current_price), "
                "change_percent = VALUES(change_percent)",
                (symbol, name, exchange, industry, ref, current, change),
            )
        stats["stocks"] = len(STOCK_FIXTURES)

        cur.execute(
            "SELECT id, symbol FROM stocks WHERE symbol IN ("
            + ",".join(["%s"] * len(STOCK_FIXTURES))
            + ")",
            [row[0] for row in STOCK_FIXTURES],
        )
        stock_ids = {symbol: stock_id for stock_id, symbol in cur.fetchall()}

        # ------------------------------------------------------ giá lịch sử
        days = _trading_days(30)
        price_rows = []
        for symbol, _name, _ex, _industry, _ref, current, _change in STOCK_FIXTURES:
            stock_id = stock_ids[symbol]
            base = Decimal(current) / Decimal(1000)
            for index, trading_day in enumerate(days):
                # Biến động nhẹ, tất định để dễ đối chiếu.
                drift = Decimal(index - len(days)) / Decimal(220)
                close = (base * (Decimal(1) + drift)).quantize(Decimal("0.01"))
                price_rows.append(
                    (
                        stock_id,
                        trading_day,
                        close,
                        close,
                        close,
                        close,
                        close,
                        1_500_000 + index * 12_000,
                        close * Decimal(1000) * Decimal(1_500_000),
                    )
                )
        cur.executemany(
            "INSERT INTO stock_prices (stock_id, trading_date, open_price, high_price, "
            "low_price, close_price, adjusted_close, volume, value_traded) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE close_price = VALUES(close_price), "
            "open_price = VALUES(open_price), high_price = VALUES(high_price), "
            "low_price = VALUES(low_price), adjusted_close = VALUES(adjusted_close), "
            "volume = VALUES(volume), value_traded = VALUES(value_traded)",
            price_rows,
        )
        stats["stock_prices"] = len(price_rows)

        # --------------------------------------------------- báo cáo tài chính
        financial_rows = []
        for symbol, (eps, roe, roa, net_profit) in FINANCIAL_FIXTURES.items():
            financial_rows.append(
                (
                    stock_ids[symbol],
                    period_end,
                    "year",
                    Decimal("4"),
                    "Quý 4/2025",
                    net_profit * 2,
                    net_profit * Decimal("1.2"),
                    net_profit,
                    net_profit * 10,
                    net_profit * 15,
                    net_profit * 5,
                    eps,
                    roe,
                    roa,
                    Decimal(str(roe)) * Decimal("0.7"),
                    "CAFEF",
                )
            )
        cur.executemany(
            "INSERT INTO stock_financials (stock_id, period_end, period_type, fiscal_quarter, "
            "fiscal_quarter_txt, revenue, operating_profit, net_profit, equity, total_assets, "
            "total_debt, eps, roe, roa, roic, source) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE revenue = VALUES(revenue), "
            "operating_profit = VALUES(operating_profit), net_profit = VALUES(net_profit), "
            "equity = VALUES(equity), total_assets = VALUES(total_assets), "
            "total_debt = VALUES(total_debt), eps = VALUES(eps), roe = VALUES(roe), "
            "roa = VALUES(roa), roic = VALUES(roic), source = VALUES(source)",
            financial_rows,
        )
        stats["stock_financials"] = len(financial_rows)

        # ------------------------------------------------------------- định giá
        valuation_rows = []
        for symbol, (pe, pb, market_cap) in VALUATION_FIXTURES.items():
            valuation_rows.append(
                (
                    stock_ids[symbol],
                    period_end,
                    "year",
                    Decimal("4"),
                    "Quý 4/2025",
                    market_cap,
                    pe,
                    pb,
                    Decimal("2.1"),
                    "CAFEF",
                )
            )
        cur.executemany(
            "INSERT INTO stock_valuations (stock_id, valuation_date, period_type, "
            "fiscal_quarter, fiscal_quarter_txt, market_cap, pe, pb, ps, source) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON DUPLICATE KEY UPDATE market_cap = VALUES(market_cap), pe = VALUES(pe), "
            "pb = VALUES(pb), ps = VALUES(ps), source = VALUES(source)",
            valuation_rows,
        )
        stats["stock_valuations"] = len(valuation_rows)

        # ------------------------------------- chỉ tiêu tài chính (screener)
        metric_rows = []
        for symbol, (eps, roe, roa, _net_profit) in FINANCIAL_FIXTURES.items():
            pe, pb, _cap = VALUATION_FIXTURES[symbol]
            values = {
                "PE": pe,
                "PB": pb,
                "EPS": eps,
                "ROE": roe,
                "ROA": roa,
                "REVENUE_GROWTH": Decimal("12.5") if roe > 15 else Decimal("6.5"),
                "NET_PROFIT_GROWTH": Decimal("18.0") if roe > 15 else Decimal("4.0"),
                "DEBT_TO_EQUITY": Decimal("0.8") if symbol != "VCB" else Decimal("6.5"),
                "CURRENT_RATIO": Decimal("1.8") if symbol != "VCB" else Decimal("1.1"),
                "NET_PROFIT_MARGIN": Decimal("15.5") if roe > 15 else Decimal("7.0"),
            }
            for code, value in values.items():
                metric_rows.append(
                    (symbol, 2025, 4, "year", period_end, code, value, "CAFEF")
                )
        cur.execute(
            "DELETE FROM stock_financial_metrics WHERE symbol IN ("
            + ",".join(["%s"] * len(FINANCIAL_FIXTURES))
            + ") AND source = 'CAFEF'",
            list(FINANCIAL_FIXTURES),
        )
        cur.executemany(
            "INSERT INTO stock_financial_metrics (symbol, fiscal_year, fiscal_quarter, "
            "period_type, data_time, metric_code, metric_value, source) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            metric_rows,
        )
        stats["stock_financial_metrics"] = len(metric_rows)

        # -------------------------------------------------------- tin tức mẫu
        cur.execute("SELECT COUNT(*) FROM news")
        if cur.fetchone()[0] == 0:
            news_rows = [
                (
                    None,
                    "MWG",
                    "Thế Giới Di Động mở rộng chuỗi bán lẻ trong quý cuối năm",
                    "Chuỗi bán lẻ tiếp tục mở mới cửa hàng tại các tỉnh thành lớn.",
                    "Nội dung fixture phục vụ kiểm thử Phase 03.1 trên database test.",
                    "CAFEF",
                    "https://example.test/news/phase031-1",
                    "phase031-1",
                    "StockMate QA Fixture",
                ),
                (
                    None,
                    "FPT",
                    "FPT công bố kết quả kinh doanh tích cực từ mảng công nghệ",
                    "Doanh thu mảng công nghệ tăng trưởng hai chữ số.",
                    "Nội dung fixture phục vụ kiểm thử Phase 03.1 trên database test.",
                    "CAFEF",
                    "https://example.test/news/phase031-2",
                    "phase031-2",
                    "StockMate QA Fixture",
                ),
                (
                    None,
                    "HPG",
                    "Hòa Phát duy trì sản lượng thép tiêu thụ ổn định",
                    "Sản lượng tiêu thụ thép xây dựng giữ mức ổn định.",
                    "Nội dung fixture phục vụ kiểm thử Phase 03.1 trên database test.",
                    "CAFEF",
                    "https://example.test/news/phase031-3",
                    "phase031-3",
                    "StockMate QA Fixture",
                ),
            ]
            cur.executemany(
                "INSERT INTO news (category_id, stock_symbol, title, summary, content, "
                "source, source_url, source_url_hash, source_name, published_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                news_rows,
            )
            stats["news"] = len(news_rows)

    conn.commit()
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="stockmate_test_runtime")
    args = parser.parse_args(argv)

    _validate(args.database)
    values = _load_env_test()

    ensure_database(values, args.database)
    conn = _connect(values, args.database)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DATABASE()")
            current = cur.fetchone()[0]
        if current != args.database:
            raise SystemExit(f"Kết nối trỏ {current!r}, mong đợi {args.database!r}")

        statements = apply_schema(conn)
        stats = seed(conn)
    finally:
        conn.close()

    print(f"OK: database `{args.database}` (loopback, prefix stockmate_test)")
    print(f"OK: áp schema test ({statements} câu lệnh DDL)")
    for table, count in stats.items():
        print(f"OK: seed {table} = {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
