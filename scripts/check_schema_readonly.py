#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Kiểm tra schema **CHỈ ĐỌC** đối chiếu migration 0001–0003 (TASK 05 — WEB10).

Nguyên tắc:
- CHỈ đọc ``information_schema`` (+ ``SELECT VERSION()``/``SELECT DATABASE()``).
  KHÔNG ``SELECT`` dữ liệu bảng, KHÔNG ghi/ALTER/DROP.
- KHÔNG in mật khẩu (chỉ in ``password_set: true/false``). Không đọc file
  ``.env`` production trừ khi chủ dự án chỉ định tường minh ``--env-file``.
- Host ngoài loopback cần ``--i-know-this-is-not-test``.

Ví dụ (chủ dự án chạy tay trên máy chủ):
  export STOCKMATE_PROD_DB_PASSWORD='...'
  python scripts/check_schema_readonly.py \\
      --host 127.0.0.1 --port 3306 --database stockmate \\
      --user stockmate_user --password-env STOCKMATE_PROD_DB_PASSWORD \\
      --i-know-this-is-not-test --json-out schema_check.json

Kiểm tra DB test local (đọc key STOCKMATE_TEST_DB_* trong .env.test):
  python scripts/check_schema_readonly.py --env-file .env.test \\
      --env-key-prefix STOCKMATE_TEST_DB_ --database-override stockmate_test_runtime

Mã thoát: 0 = đạt (không thiếu cột/index bắt buộc), 1 = có thiếu, 2 = lỗi đầu vào.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass


# --------------------------------------------------------------------------- #
# Kỳ vọng schema — nguồn: alembic/versions/0001..0003 + model/endpoint đang dùng
# --------------------------------------------------------------------------- #
MIGRATION_EXPECTATIONS: dict[str, dict[str, Any]] = {
    "0001_user_sessions": {
        "table": "user_sessions",
        "columns": [
            "id", "user_id", "refresh_token_hash", "previous_token_hash",
            "token_family_id", "device_name", "user_agent", "ip_address",
            "created_at", "last_used_at", "expires_at", "revoked_at",
            "revoked_reason",
        ],
        "indexes": [
            "idx_user_sessions_user",
            "idx_user_sessions_family",
            "idx_user_sessions_expires",
            "uq_user_sessions_refresh_hash",
        ],
    },
    "0002_session_token_history": {
        "table": "user_session_token_history",
        "columns": ["id", "session_id", "token_hash", "replaced_at"],
        "indexes": ["idx_session_history_session", "uq_session_history_hash"],
    },
    "0003_alert_direction_push": {
        "columns_by_table": {
            "price_alerts": ["direction"],
            "notifications": [
                "push_attempts",
                "push_next_retry_at",
                "push_ticket_id",
                "push_receipt_status",
            ],
            "news_push_logs": [
                "status", "attempts", "next_retry_at", "ticket_id", "receipt_status",
            ],
            "push_devices": ["last_ticket_id"],
        },
        "indexes_by_table": {
            "notifications": ["idx_notifications_push_retry"],
            "news_push_logs": ["idx_news_push_logs_retry"],
            "push_devices": ["idx_push_devices_ticket"],
        },
    },
}

#: Cột ứng dụng THỰC SỰ đọc/ghi (đối chiếu endpoint + script cron).
APP_REQUIRED_COLUMNS: dict[str, list[str]] = {
    "price_alerts": [
        "id", "user_id", "symbol", "target_price", "direction", "is_enabled",
        "is_triggered", "last_checked_price", "triggered_at", "created_at",
        "updated_at",
    ],
    "notifications": [
        "id", "user_id", "alert_id", "symbol", "notification_type", "title",
        "message", "current_price", "target_price", "is_read", "push_status",
        "push_sent_at", "push_attempts", "push_next_retry_at", "push_ticket_id",
        "push_receipt_status", "created_at",
    ],
    "push_devices": [
        "id", "user_id", "expo_push_token", "platform", "device_name",
        "is_active", "last_ticket_id", "last_seen_at", "created_at", "updated_at",
    ],
    "news_push_logs": [
        "id", "user_id", "news_id", "pushed_at", "status", "attempts",
        "next_retry_at", "ticket_id", "receipt_status",
    ],
    "notification_settings": [
        "id", "user_id", "news_notification", "price_notification",
        "watchlist_notification", "system_notification", "created_at", "updated_at",
    ],
    "watchlist_price_alert_logs": [
        "id", "user_id", "stock_id", "symbol", "trading_date", "reference_price",
        "current_price", "change_percent", "direction", "threshold_level",
        "notification_id", "created_at",
    ],
    "user_sessions": [
        "id", "user_id", "refresh_token_hash", "token_family_id", "expires_at",
        "revoked_at",
    ],
    "user_session_token_history": ["id", "session_id", "token_hash", "replaced_at"],
    "watchlists": ["id", "user_id", "stock_id", "created_at"],
    "investment_portfolios": ["id", "user_id", "name"],
    "investment_transactions": ["id", "portfolio_id", "symbol", "transaction_type"],
    "investment_fee_settings": [
        "id", "portfolio_id", "buy_fee_rate", "sell_fee_rate", "sell_tax_rate",
    ],
    "users": ["id", "username", "email", "password_hash", "role", "is_active"],
}

#: Bảng cá nhân PHẢI có cột ``user_id`` để xoá tài khoản không sót dữ liệu.
USER_ID_TABLES = [
    "user_sessions", "notification_settings", "notifications", "price_alerts",
    "watchlists", "watchlist_price_alert_logs", "push_devices", "news_push_logs",
    "investment_portfolios",
]


def read_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        raise FileNotFoundError(str(path))
    for line in path.read_text(encoding="utf-8").splitlines():
        text_line = line.strip()
        if not text_line or text_line.startswith("#") or "=" not in text_line:
            continue
        key, _, value = text_line.partition("=")
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data


def resolve_connection(args: argparse.Namespace) -> dict[str, Any]:
    host = args.host
    port = args.port
    database = args.database
    user = args.user
    password = os.environ.get(args.password_env, "") if args.password_env else ""

    if args.env_file:
        values = read_env_file(Path(args.env_file))
        prefix = args.env_key_prefix or ""
        host = host or "127.0.0.1"
        port = port or int(values.get(f"{prefix}PORT") or values.get("DB_PORT") or 3306)
        user = user or values.get(f"{prefix}USER") or values.get("DB_USER") or ""
        password = (
            password or values.get(f"{prefix}PASSWORD") or values.get("DB_PASSWORD") or ""
        )
        database = database or values.get(f"{prefix}NAME") or values.get("DB_NAME") or ""
    if args.database_override:
        database = args.database_override

    if not (database and user):
        raise ValueError("Thiếu database hoặc user (dùng --database/--user hoặc --env-file).")
    if not host:
        host = "127.0.0.1"
    if not port:
        port = 3306

    return {
        "host": host,
        "port": int(port),
        "database": database,
        "user": user,
        "password": password,
    }


def fetch_metadata(host: str, port: int, database: str, user: str, password: str) -> dict[str, Any]:
    """Đọc metadata từ information_schema (KHÔNG đọc dữ liệu bảng)."""
    from sqlalchemy import create_engine, text

    url = (
        f"mysql+pymysql://{quote_plus(user)}:{quote_plus(password)}"
        f"@{host}:{port}/{database}?charset=utf8mb4"
    )
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            server_version = str(conn.execute(text("SELECT VERSION()")).scalar() or "")
            current = str(conn.execute(text("SELECT DATABASE()")).scalar() or "")
            if current != database:
                raise RuntimeError("Database không khớp sau khi kết nối.")
            columns: dict[str, set[str]] = {}
            column_types: dict[str, dict[str, str]] = {}
            for table, column, ctype in conn.execute(
                text(
                    "SELECT table_name, column_name, column_type "
                    "FROM information_schema.columns WHERE table_schema = :db"
                ),
                {"db": database},
            ).all():
                columns.setdefault(str(table), set()).add(str(column))
                column_types.setdefault(str(table), {})[str(column)] = str(ctype)
            indexes: dict[str, set[str]] = {}
            for table, index_name in conn.execute(
                text(
                    "SELECT DISTINCT table_name, index_name "
                    "FROM information_schema.statistics WHERE table_schema = :db"
                ),
                {"db": database},
            ).all():
                indexes.setdefault(str(table), set()).add(str(index_name))
            alembic_versions: list[str] = []
            if "alembic_version" in columns:
                alembic_versions = [
                    str(row[0])
                    for row in conn.execute(text("SELECT version_num FROM alembic_version")).all()
                ]
    finally:
        engine.dispose()
    return {
        "server_version": server_version,
        "tables": sorted(columns.keys()),
        "columns": {key: sorted(value) for key, value in columns.items()},
        "column_types": column_types,
        "indexes": {key: sorted(value) for key, value in indexes.items()},
        "alembic_version": alembic_versions,
    }


def evaluate(meta: dict[str, Any]) -> dict[str, Any]:
    """So sánh metadata thật với kỳ vọng migration + ứng dụng."""
    tables = set(meta["tables"])
    columns: dict[str, set[str]] = {key: set(value) for key, value in meta["columns"].items()}
    indexes: dict[str, set[str]] = {key: set(value) for key, value in meta["indexes"].items()}

    report: dict[str, Any] = {"missing": [], "present": [], "notes": []}

    def check_columns(table: str, expected: list[str], source: str) -> None:
        if table not in tables:
            report["missing"].append(
                {"table": table, "column": "*", "source": source, "reason": "bảng chưa tồn tại"}
            )
            return
        for column in expected:
            entry = {"table": table, "column": column, "source": source}
            if column in columns.get(table, set()):
                report["present"].append(entry)
            else:
                report["missing"].append({**entry, "reason": "thiếu cột"})

    def check_indexes(table: str, expected: list[str], source: str) -> None:
        if table not in tables:
            report["missing"].append(
                {"table": table, "index": "*", "source": source, "reason": "bảng chưa tồn tại"}
            )
            return
        for index in expected:
            entry = {"table": table, "index": index, "source": source}
            if index in indexes.get(table, set()):
                report["present"].append(entry)
            else:
                report["missing"].append({**entry, "reason": "thiếu index"})

    # 0001 / 0002 / 0003
    for migration, spec in MIGRATION_EXPECTATIONS.items():
        if "table" in spec:
            check_columns(spec["table"], spec["columns"], migration)
            check_indexes(spec["table"], spec["indexes"], migration)
        for table, cols in spec.get("columns_by_table", {}).items():
            check_columns(table, cols, migration)
        for table, names in spec.get("indexes_by_table", {}).items():
            check_indexes(table, names, migration)

    # Ứng dụng
    for table, cols in APP_REQUIRED_COLUMNS.items():
        check_columns(table, cols, "app")

    # user_id cho các bảng cá nhân (xoá tài khoản)
    for table in USER_ID_TABLES:
        if table in tables and "user_id" not in columns.get(table, set()):
            report["missing"].append(
                {
                    "table": table,
                    "column": "user_id",
                    "source": "account_deletion",
                    "reason": "thiếu cột user_id ⇒ xoá tài khoản có thể bỏ sót dữ liệu",
                }
            )

    for table in MIGRATION_EXPECTATIONS["0003_alert_direction_push"]["columns_by_table"]:
        if table not in tables:
            report["notes"].append(
                f"Bảng {table} chưa tồn tại trong DB này ⇒ migration 0003 bỏ qua bảng đó."
            )

    types = meta.get("column_types", {})
    if "price_alerts" in types and "direction" in types["price_alerts"]:
        report["notes"].append(f"price_alerts.direction kiểu: {types['price_alerts']['direction']}")
    if "users" in types:
        report["notes"].append(
            "users.password_hash kiểu: " + types["users"].get("password_hash", "?")
        )

    report["alembic_version"] = meta.get("alembic_version", [])
    if not meta.get("alembic_version"):
        report["notes"].append(
            "Chưa có bản ghi alembic_version ⇒ DB này chưa được Alembic quản lý "
            "(hoặc chạy migration bằng tay). Chỉ đối chiếu cột/index thực tế."
        )
    report["ok"] = len(report["missing"]) == 0
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kiểm tra schema chỉ đọc (TASK 05 — WEB10).")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--database")
    parser.add_argument("--user")
    parser.add_argument(
        "--password-env",
        default="STOCKMATE_SCHEMA_DB_PASSWORD",
        help="Tên biến môi trường chứa mật khẩu (không truyền mật khẩu qua CLI).",
    )
    parser.add_argument("--env-file", help="Đọc DB_* từ file .env (chỉ khi chủ dự án chỉ định).")
    parser.add_argument("--env-key-prefix", default="", help="Tiền tố key trong --env-file.")
    parser.add_argument("--database-override", help="Ghi đè tên DB (vd stockmate_test_runtime).")
    parser.add_argument("--i-know-this-is-not-test", action="store_true")
    parser.add_argument("--json-out", help="Ghi kết quả JSON ra file.")
    args = parser.parse_args(argv)

    try:
        conn = resolve_connection(args)
    except Exception as exc:  # noqa: BLE001
        print(f"LỖI ĐẦU VÀO: {exc}", file=sys.stderr)
        return 2

    if conn["host"] not in {"127.0.0.1", "localhost", "::1"} and not args.i_know_this_is_not_test:
        print("TỪ CHỐI: host ngoài loopback cần --i-know-this-is-not-test", file=sys.stderr)
        return 2

    # Database Safety Gate của dự án (giống `dump_schema_readonly.py`) — bắt buộc
    # mọi kết nối đều đi qua kiểm tra môi trường/DB trước khi mở engine.
    api_root = Path(__file__).resolve().parents[1]
    if str(api_root) not in sys.path:
        sys.path.insert(0, str(api_root))
    from app.core.db_safety import UnsafeDatabaseConfig, validate_database_config

    try:
        validate_database_config(
            app_env="production" if args.i_know_this_is_not_test else "testing",
            host=conn["host"],
            port=conn["port"],
            database=conn["database"],
            user=conn["user"],
            password=conn["password"],
            allow_production=args.i_know_this_is_not_test,
        )
    except UnsafeDatabaseConfig as exc:
        print(f"TỪ CHỐI (database safety gate): {exc}", file=sys.stderr)
        return 2

    # Tóm tắt kết nối — TUYỆT ĐỐI không in mật khẩu.
    print(
        "Kết nối (chỉ đọc): "
        f"user={conn['user']} host={conn['host']}:{conn['port']} db={conn['database']} "
        f"password_set={'true' if conn['password'] else 'false'}"
    )

    try:
        meta = fetch_metadata(
            conn["host"], conn["port"], conn["database"], conn["user"], conn["password"]
        )
    except Exception as exc:  # noqa: BLE001
        print(f"KHÔNG KẾT NỐI ĐƯỢC: {type(exc).__name__}", file=sys.stderr)
        return 2

    report = evaluate(meta)
    result = {
        "database": conn["database"],
        "host": conn["host"],
        "port": conn["port"],
        "server_version": meta["server_version"],
        "table_count": len(meta["tables"]),
        "tables": meta["tables"],
        "ok": report["ok"],
        "missing": report["missing"],
        "checked": len(report["present"]) + len(report["missing"]),
        "notes": report["notes"],
        "alembic_version": report["alembic_version"],
        "focus_tables": {
            t: sorted(meta["column_types"].get(t, {}).keys())
            for t in ("price_alerts", "notifications", "push_devices", "news_push_logs")
            if t in meta["column_types"]
        },
    }

    print(f"Server: MariaDB/MySQL {meta['server_version']} | bảng: {len(meta['tables'])}")
    print(f"Đã kiểm {result['checked']} mục — thiếu: {len(report['missing'])}")
    for item in report["missing"]:
        print("  THIẾU:", json.dumps(item, ensure_ascii=False))
    for note in report["notes"]:
        print("  GHI CHÚ:", note)
    print("KẾT LUẬN:", "ĐẠT" if report["ok"] else "KHÔNG ĐẠT")

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(f"Đã ghi báo cáo: {args.json_out}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
