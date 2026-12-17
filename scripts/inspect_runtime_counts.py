"""Đọc (chỉ SELECT) số dòng dữ liệu QA trong database runtime local.

Phase 05 / R01.4 / R11: xác minh dữ liệu QA không bị mất sau khi chạy regression.
Không in mật khẩu; chỉ kết nối loopback + DB ``stockmate_test_runtime``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
TABLES = (
    "users",
    "investment_portfolios",
    "investment_transactions",
    "watchlists",
    "price_alerts",
    "user_sessions",
)


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.path.insert(0, str(BASE_DIR))
    from app.core.db_safety import classify_host

    env = load_env(BASE_DIR / ".env.test")
    host = env.get("STOCKMATE_TEST_DB_HOST", "127.0.0.1")
    port = int(env.get("STOCKMATE_TEST_DB_PORT", "3306"))
    user = env.get("STOCKMATE_TEST_DB_USER", "")
    password = env.get("STOCKMATE_TEST_DB_PASSWORD", "")
    database = os.environ.get("STOCKMATE_RUNTIME_DB", "stockmate_test_runtime")

    if classify_host(host) != "loopback":
        print(f"TỪ CHỐI: host {host!r} không loopback.")
        return 2
    if not database.startswith("stockmate_test"):
        print(f"TỪ CHỐI: database {database!r} không thuộc miền test.")
        return 2

    import pymysql

    conn = pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        connect_timeout=5,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT DATABASE()")
            current = cur.fetchone()[0]
            print(f"database={current}")
            for table in TABLES:
                try:
                    cur.execute(f"SELECT COUNT(*) FROM `{table}`")
                    print(f"{table}={cur.fetchone()[0]}")
                except Exception as exc:  # noqa: BLE001
                    print(f"{table}=ERR:{type(exc).__name__}")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
