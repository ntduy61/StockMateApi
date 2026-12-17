#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phân loại trạng thái database trước khi chạy Alembic (Phase 02C).

Công cụ **chỉ đọc metadata** (information_schema) — không sửa dữ liệu, không stamp,
không chạy migration. Mục đích: trả lời "DB này đang ở trạng thái nào?" trước khi
chủ dự án quyết định ``upgrade`` hay ``stamp``.

4 trạng thái được phân biệt:

1. ``fresh_database`` — DB trống (chưa có bảng nghiệp vụ, chưa có alembic_version).
2. ``existing_unmanaged`` — có bảng nghiệp vụ nhưng **chưa** có alembic_version,
   chưa có ``user_sessions``.
3. ``existing_with_user_sessions`` — có bảng ``user_sessions`` nhưng chưa có
   alembic_version (bảng do ai đó tạo tay).
4. ``alembic_managed`` — đã có bảng ``alembic_version``.

Ví dụ (MariaDB test local):

    python scripts/db_state.py --host 127.0.0.1 --database stockmate_test \
        --user stockmate_test_user --password-env STOCKMATE_TEST_DB_PASSWORD

Với môi trường khác loopback, phải thêm ``--i-know-this-is-not-test`` (chỉ đọc).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.parse import quote_plus

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from sqlalchemy import create_engine, inspect, text

SERVICE_TABLES = {"users", "stocks", "watchlists"}
SESSION_TABLE = "user_sessions"
ALEMBIC_TABLE = "alembic_version"
HISTORY_TABLE = "user_session_token_history"


def classify(inspector) -> dict:
    tables = set(inspector.get_table_names())
    state: dict[str, object] = {
        "tables": sorted(tables),
        "has_alembic_version": ALEMBIC_TABLE in tables,
        "has_user_sessions": SESSION_TABLE in tables,
        "has_token_history": HISTORY_TABLE in tables,
        "service_tables_present": sorted(SERVICE_TABLES & tables),
    }

    if ALEMBIC_TABLE in tables:
        state["state"] = "alembic_managed"
    elif SESSION_TABLE in tables:
        state["state"] = "existing_with_user_sessions"
    elif SERVICE_TABLES & tables:
        state["state"] = "existing_unmanaged"
    else:
        state["state"] = "fresh_database"

    if SESSION_TABLE in tables:
        state["user_sessions_columns"] = sorted(
            column["name"] for column in inspector.get_columns(SESSION_TABLE)
        )
        state["user_sessions_indexes"] = sorted(
            index["name"] for index in inspector.get_indexes(SESSION_TABLE)
        )
    return state


def recommendation(state: dict) -> list[str]:
    kind = state["state"]
    if kind == "alembic_managed":
        return [
            "DB đã được Alembic quản lý.",
            "Chạy: alembic current  → xem revision hiện tại",
            "Chạy: alembic upgrade head → áp migration còn thiếu (SAU KHI backup).",
        ]
    if kind == "fresh_database":
        return [
            "DB trống: alembic upgrade head tạo alembic_version + user_sessions.",
            "Lưu ý: migration 0001 tạo FK tới bảng users ⇒ schema nghiệp vụ (Script.sql)"
            " phải tồn tại trước, nếu không FK sẽ lỗi.",
        ]
    if kind == "existing_unmanaged":
        return [
            "DB có schema nghiệp vụ nhưng CHƯA có alembic_version.",
            "Khuyến nghị: backup → alembic upgrade head (0001 tự bỏ qua nếu bảng đã có).",
            "KHÔNG tự động stamp khi chưa xác minh cột user_sessions.",
        ]
    return [
        "DB đã có bảng user_sessions nhưng CHƯA có alembic_version.",
        "Kiểm tra cột bắt buộc: refresh_token_hash, previous_token_hash,"
        " token_family_id, expires_at, revoked_at, revoked_reason.",
        "Nếu schema khớp ⇒ alembic upgrade head (0001 không tạo lại) hoặc"
        " alembic stamp 0001_user_sessions rồi upgrade head.",
        "Nếu thiếu cột ⇒ KHÔNG stamp; xử lý thủ công trước.",
    ]



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3306)
    parser.add_argument("--database", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument(
        "--password-env",
        default="STOCKMATE_TEST_DB_PASSWORD",
        help="Tên biến môi trường chứa mật khẩu (không truyền mật khẩu qua CLI).",
    )
    parser.add_argument(
        "--i-know-this-is-not-test",
        action="store_true",
        help="Cho phép host ngoài loopback (công cụ chỉ đọc, không sửa dữ liệu).",
    )
    parser.add_argument("--json", action="store_true", help="Xuất JSON.")
    args = parser.parse_args(argv)

    if (
        args.host not in {"127.0.0.1", "localhost", "::1"}
        and not args.i_know_this_is_not_test
    ):
        print(
            "TỪ CHỐI: host ngoài loopback. Nếu thực sự cần (chỉ đọc), thêm "
            "--i-know-this-is-not-test.",
            file=sys.stderr,
        )
        return 2

    password = os.environ.get(args.password_env, "")
    if not password:
        print(
            f"Thiếu biến môi trường {args.password_env} (mật khẩu DB).",
            file=sys.stderr,
        )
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
    try:
        with engine.connect() as connection:
            version = connection.execute(text("SELECT VERSION()")).scalar()
            current_db = connection.execute(text("SELECT DATABASE()")).scalar()
            sql_mode = connection.execute(text("SELECT @@sql_mode")).scalar()
            state = classify(inspect(connection))
    finally:
        engine.dispose()

    state["server_version"] = version
    state["connected_database"] = current_db
    state["sql_mode"] = sql_mode

    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0

    print(f"Server            : {version}")
    print(f"Database          : {current_db}")
    print(f"Trạng thái        : {state['state']}")
    print(f"Có alembic_version: {state['has_alembic_version']}")
    print(f"Có user_sessions  : {state['has_user_sessions']}")
    print(f"Có token history  : {state['has_token_history']}")
    print(f"Bảng nghiệp vụ    : {', '.join(state['service_tables_present']) or '(không)'}")
    print(f"Tổng số bảng      : {len(state['tables'])}")
    if state.get("user_sessions_columns"):
        print(f"Cột user_sessions : {', '.join(state['user_sessions_columns'])}")
        print(f"Index             : {', '.join(state['user_sessions_indexes'])}")
    print()
    print("Khuyến nghị:")
    for line in recommendation(state):
        print(f"  - {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
