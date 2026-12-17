#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Xuất schema production **CHỈ ĐỌC** — không đọc dữ liệu người dùng (Phase 02D).

Mục đích: chủ dự án chạy trên máy của mình để lấy DDL thật (cột/index/FK) phục vụ
đối chiếu migration. Script KHÔNG chạy bởi Phase 02D và KHÔNG kết nối production
trong phase này.

An toàn:
- Chỉ dùng ``SHOW CREATE TABLE`` và ``information_schema`` (metadata).
- Không chạy SELECT trên bảng nghiệp vụ.
- Mật khẩu đọc từ biến môi trường (không truyền qua CLI, không ghi ra file).
- Bắt buộc ``--i-know-this-is-not-test`` nếu host ngoài loopback.

Ví dụ (trên máy chủ production, do chủ dự án chạy):
    export STOCKMATE_PROD_DB_PASSWORD='...'
    python scripts/dump_schema_readonly.py \
        --host 127.0.0.1 --database stockmate --user stockmate_user \
        --password-env STOCKMATE_PROD_DB_PASSWORD \
        --i-know-this-is-not-test --out schema_production.sql
"""

from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import quote_plus

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from sqlalchemy import create_engine, text

METADATA_QUERIES = {
    "tables": (
        "SELECT table_name, engine, table_collation "
        "FROM information_schema.tables WHERE table_schema = :db ORDER BY table_name"
    ),
    "columns": (
        "SELECT table_name, column_name, column_type, is_nullable, column_default, "
        "extra, column_key FROM information_schema.columns "
        "WHERE table_schema = :db ORDER BY table_name, ordinal_position"
    ),
    "indexes": (
        "SELECT table_name, index_name, non_unique, seq_in_index, column_name, "
        "sub_part, index_type FROM information_schema.statistics "
        "WHERE table_schema = :db ORDER BY table_name, index_name, seq_in_index"
    ),
    "foreign_keys": (
        "SELECT table_name, constraint_name, column_name, "
        "referenced_table_name, referenced_column_name "
        "FROM information_schema.key_column_usage "
        "WHERE table_schema = :db AND referenced_table_name IS NOT NULL "
        "ORDER BY table_name, constraint_name"
    ),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=3306)
    parser.add_argument("--database", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument(
        "--password-env",
        default="STOCKMATE_PROD_DB_PASSWORD",
        help="Tên biến môi trường chứa mật khẩu (không truyền qua CLI).",
    )
    parser.add_argument("--i-know-this-is-not-test", action="store_true")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)

    if (
        args.host not in {"127.0.0.1", "localhost", "::1"}
        and not args.i_know_this_is_not_test
    ):
        print("TỪ CHỐI: host ngoài loopback cần --i-know-this-is-not-test", file=sys.stderr)
        return 2

    password = os.environ.get(args.password_env, "")
    if not password:
        print(f"Thiếu biến môi trường {args.password_env}", file=sys.stderr)
        return 2

    from app.core.db_safety import UnsafeDatabaseConfig, validate_database_config

    try:
        validate_database_config(
            app_env="production" if args.i_know_this_is_not_test else "testing",
            host=args.host,
            port=args.port,
            database=args.database,
            user=args.user,
            password=password,
            allow_production=args.i_know_this_is_not_test,
        )
    except UnsafeDatabaseConfig as exc:
        print(f"TỪ CHỐI (database safety gate): {exc}", file=sys.stderr)
        return 2

    url = (
        f"mysql+pymysql://{quote_plus(args.user)}:{quote_plus(password)}"
        f"@{args.host}:{args.port}/{args.database}?charset=utf8mb4"
    )
    engine = create_engine(url, pool_pre_ping=True)
    lines: list[str] = []
    try:
        with engine.connect() as conn:
            engine_name = conn.execute(text("SELECT VERSION()")).scalar()
            current = conn.execute(text("SELECT DATABASE()")).scalar()
            if current != args.database:
                print("Database không khớp sau khi kết nối", file=sys.stderr)
                return 2
            lines.append(f"-- Schema dump read-only: {current} | server={engine_name}")
            lines.append("-- Chỉ metadata; KHÔNG chứa dữ liệu người dùng.\n")

            for name, query in METADATA_QUERIES.items():
                rows = conn.execute(text(query), {"db": args.database}).mappings().all()
                lines.append(f"-- ===== {name} ({len(rows)} dòng) =====")
                for row in rows:
                    lines.append(
                        "-- " + " | ".join(f"{key}={value}" for key, value in row.items())
                    )
                lines.append("")

            tables = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = :db ORDER BY table_name"
                    ),
                    {"db": args.database},
                )
            ]
            lines.append("-- ===== SHOW CREATE TABLE =====")
            for table in tables:
                safe = table.replace("`", "``")
                ddl = conn.execute(text(f"SHOW CREATE TABLE `{safe}`")).fetchone()
                lines.append(f"\n-- {table}\n{ddl[1]};\n")
    finally:
        engine.dispose()

    with open(args.out, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))
    print(f"Đã ghi metadata vào {args.out} (không chứa dữ liệu bảng)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
