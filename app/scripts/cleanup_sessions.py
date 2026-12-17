#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Dọn phiên đăng nhập hết hạn & lịch sử token cũ (Phase 02C/02D).

Chạy định kỳ bằng cron/systemd timer (khuyến nghị 1 lần/ngày, giờ ít tải):

    python -m app.scripts.cleanup_sessions --dry-run
    python -m app.scripts.cleanup_sessions
    python -m app.scripts.cleanup_sessions --batch-size 500 --max-batches 20 --json

Chỉ xoá **dữ liệu phiên** (`user_sessions` / `user_session_token_history`),
không đụng dữ liệu người dùng, danh mục hay dữ liệu thị trường.
Không log token/hash.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from app.services.session_service import cleanup_expired_sessions

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None, *, session_factory=None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chỉ đếm số bản ghi sẽ xoá, không thay đổi dữ liệu.",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        default=None,
        help="Số ngày giữ lại sau khi phiên hết hạn/bị thu hồi (mặc định theo cấu hình).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Số bản ghi xoá mỗi transaction (mặc định 500).",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=None,
        help="Giới hạn số lô mỗi lần chạy (mặc định không giới hạn).",
    )
    parser.add_argument("--json", action="store_true", help="In kết quả dạng JSON.")
    args = parser.parse_args(argv)

    if args.batch_size <= 0:
        print("batch-size phải > 0", file=sys.stderr)
        return {"exit_code": 2, "error": "invalid_batch_size"}

    if session_factory is None:
        from app.db.database import SessionLocal

        session_factory = SessionLocal

    started = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    db = session_factory()
    try:
        result = cleanup_expired_sessions(
            db,
            retention_days=args.retention_days,
            dry_run=args.dry_run,
            batch_size=args.batch_size,
            max_batches=args.max_batches,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("Lỗi cleanup_sessions")
        return {
            "exit_code": 1,
            "error": type(exc).__name__,
            "started_at": started_at,
        }
    finally:
        db.close()

    mode = "DRY-RUN" if args.dry_run else "DELETED"
    duration = round(time.monotonic() - started, 3)
    summary = {
        "exit_code": 0,
        "mode": mode,
        "started_at": started_at,
        "duration_seconds": duration,
        "sessions_deleted": result["sessions_deleted"],
        "token_history_deleted": result["token_history_deleted"],
        "records_affected": result["sessions_deleted"]
        + result["token_history_deleted"],
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(
            f"[{mode}] sessions={summary['sessions_deleted']} "
            f"token_history={summary['token_history_deleted']} "
            f"duration_s={duration}"
        )
    return summary


if __name__ == "__main__":
    outcome = main()
    raise SystemExit(int(outcome.get("exit_code", 1)))
