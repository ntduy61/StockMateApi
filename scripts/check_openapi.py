#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Kiểm tra OpenAPI: không trùng operationId, không mất endpoint (Phase 02C CI).

Chỉ đọc schema trong bộ nhớ — không kết nối DB, không gọi mạng.

Cách dùng:
    python scripts/check_openapi.py            # in thống kê
    python scripts/check_openapi.py --min-paths 65 --min-operations 78

Exit code 1 nếu có operationId trùng hoặc số path/operation thấp hơn ngưỡng.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# Giá trị mặc định AN TOÀN cho CI (không phải secret thật, không kết nối DB).
os.environ.setdefault("APP_ENV", "testing")
os.environ.setdefault("JWT_SECRET_KEY", "ci-only-jwt-secret-0123456789abcdefghijkl")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_NAME", "stockmate_test")
os.environ.setdefault("DB_USER", "stockmate_test_user")
os.environ.setdefault("DB_PASSWORD", "ci-only-not-used")

from app.main import app  # noqa: E402

METHODS = {"get", "post", "put", "patch", "delete", "options", "head", "trace"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-paths", type=int, default=0)
    parser.add_argument("--min-operations", type=int, default=0)
    args = parser.parse_args(argv)

    schema = app.openapi()
    paths = schema.get("paths", {})

    operations = []
    for path, item in paths.items():
        for method, operation in item.items():
            if method.lower() in METHODS and isinstance(operation, dict):
                operations.append((operation.get("operationId"), method.upper(), path))

    operation_ids = [operation_id for operation_id, _, _ in operations if operation_id]
    duplicates = [
        operation_id
        for operation_id, count in Counter(operation_ids).items()
        if count > 1
    ]
    missing = [
        f"{method} {path}" for operation_id, method, path in operations if not operation_id
    ]

    print(f"paths={len(paths)}")
    print(f"operations={len(operations)}")
    print(f"duplicate_operation_ids={len(duplicates)}")
    for duplicate in duplicates:
        print(f"  DUPLICATE: {duplicate}")
    print(f"operations_without_id={len(missing)}")
    for item in missing:
        print(f"  NO-ID: {item}")

    failed = False
    if duplicates:
        failed = True
    if len(paths) < args.min_paths:
        print(f"LỖI: số path ({len(paths)}) < ngưỡng {args.min_paths}")
        failed = True
    if len(operations) < args.min_operations:
        print(f"LỖI: số operation ({len(operations)}) < ngưỡng {args.min_operations}")
        failed = True

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
