#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tạo database + user MariaDB **chỉ dùng cho test** (Phase 02C).

Nguyên tắc an toàn:
- Chỉ chấp nhận host loopback (``127.0.0.1`` / ``localhost`` / ``::1``).
- Tên database **bắt buộc** bắt đầu bằng ``stockmate_test``.
- Tên user test **bắt buộc** bắt đầu bằng ``stockmate_test``.
- Chỉ GRANT trên đúng database test (không cấp quyền toàn cục).
- Không in/ghi mật khẩu. Mật khẩu admin & mật khẩu user test đọc từ biến môi trường.
- Không bao giờ ``DROP DATABASE`` / ``DROP TABLE`` database khác.

Ví dụ (PowerShell):

    $env:STOCKMATE_TEST_ADMIN_PASSWORD = "<mat-khau-root-local>"
    $env:STOCKMATE_TEST_DB_PASSWORD    = "<mat-khau-test>"
    python scripts/setup_test_db.py

Sau đó copy ``.env.test.example`` → ``.env.test`` và điền cùng giá trị.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

import pymysql

# Windows console mặc định cp1252/cp437 ⇒ ép UTF-8 để in tiếng Việt an toàn khi redirect.
try:  # pragma: no cover - phụ thuộc môi trường
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_NAME_RE = re.compile(r"^stockmate_test[a-z0-9_]*$")
_USER_RE = re.compile(r"^stockmate_test[a-z0-9_]*$")


def _validate(host: str, database: str, user: str) -> None:
    from app.core.db_safety import classify_host

    if classify_host(host) != "loopback":
        raise SystemExit(
            f"TỪ CHỐI: host={host!r} không phải loopback. Script này chỉ dùng cho MariaDB test local."
        )
    if not _NAME_RE.match(database):
        raise SystemExit(
            f"TỪ CHỐI: database={database!r} phải bắt đầu bằng 'stockmate_test'."
        )
    if not _USER_RE.match(user):
        raise SystemExit(
            f"TỪ CHỐI: user={user!r} phải bắt đầu bằng 'stockmate_test'."
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3306)
    parser.add_argument("--database", default="stockmate_test")
    parser.add_argument("--user", default="stockmate_test_user")
    parser.add_argument("--admin-user", default="root")
    parser.add_argument(
        "--admin-password-env",
        default="STOCKMATE_TEST_ADMIN_PASSWORD",
        help="Tên biến môi trường chứa mật khẩu admin MariaDB",
    )
    parser.add_argument(
        "--password-env",
        default="STOCKMATE_TEST_DB_PASSWORD",
        help="Tên biến môi trường chứa mật khẩu user test sẽ tạo",
    )
    args = parser.parse_args(argv)

    _validate(args.host, args.database, args.user)

    admin_password = os.environ.get(args.admin_password_env, "")
    test_password = os.environ.get(args.password_env, "")
    if not admin_password:
        return _fail(
            f"Thiếu biến môi trường {args.admin_password_env} (mật khẩu admin MariaDB local)."
        )
    if not test_password:
        return _fail(
            f"Thiếu biến môi trường {args.password_env} (mật khẩu cho user test)."
        )

    # R01.4: guard dùng chung (loopback + DB/user prefix test + mật khẩu).
    from app.core.db_safety import UnsafeDatabaseConfig, validate_database_config

    try:
        validate_database_config(
            app_env="testing",
            host=args.host,
            port=args.port,
            database=args.database,
            user=args.user,
            password=test_password,
        )
    except UnsafeDatabaseConfig as exc:
        return _fail(f"TỪ CHỐI (database safety gate): {exc}")

    try:
        conn = pymysql.connect(
            host=args.host,
            port=args.port,
            user=args.admin_user,
            password=admin_password,
            charset="utf8mb4",
            connect_timeout=5,
        )
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Không kết nối được MariaDB local: {type(exc).__name__}")

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION()")
            version = cur.fetchone()[0]
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{args.database}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            for host in ("localhost", "127.0.0.1"):
                cur.execute(
                    f"CREATE USER IF NOT EXISTS '{args.user}'@'{host}' "
                    "IDENTIFIED BY %s",
                    (test_password,),
                )
                cur.execute(
                    f"ALTER USER '{args.user}'@'{host}' IDENTIFIED BY %s",
                    (test_password,),
                )
                # Chỉ quyền trên các database test (prefix `stockmate_test%`):
                # bao gồm `stockmate_test`, `stockmate_test_mig`, ...
                # KHÔNG cấp global privilege.
                cur.execute(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, "
                    f"REFERENCES, INDEX, ALTER, CREATE TEMPORARY TABLES, "
                    f"LOCK TABLES, SHOW VIEW, CREATE VIEW, EVENT, TRIGGER "
                    f"ON `stockmate_test%`.* TO '{args.user}'@'{host}'"
                )
            cur.execute("FLUSH PRIVILEGES")
        conn.commit()
    finally:
        conn.close()

    print(f"OK: MariaDB {version}")
    print(f"OK: database `{args.database}` sẵn sàng")
    print(f"OK: user `{args.user}` chỉ có quyền trên `{args.database}` (localhost + 127.0.0.1)")
    return 0


def _fail(message: str) -> int:
    print(f"LỖI: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
