"""Chạy cron job có lock + timeout + ghi sync_logs (Phase 02D / Task 09/15).

Cách dùng (cron gọi qua wrapper ``flock`` hoặc trực tiếp):

    python -m app.scripts.job_runner sync_prices
    python -m app.scripts.job_runner cleanup_sessions --dry-run
    python -m app.scripts.job_runner price_alerts --json

Exit code:
- ``0`` thành công
- ``1`` job lỗi
- ``2`` bỏ qua vì job khác đang chạy (lock)
- ``3`` timeout hoặc cấu hình job không hợp lệ

Ghi chú: lock file dùng OS advisory lock nên process bị kill vẫn nhả khoá.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from typing import Callable

from app.core.config import get_settings
from app.core.job_lock import JobLock
from app.services.sync_status import sync_run

logger = logging.getLogger("stockmate.jobs")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_SKIPPED_LOCKED = 2
EXIT_TIMEOUT_OR_CONFIG = 3


def _job_sync_stocks():
    from app.scripts.sync_stocks import sync_stocks

    return sync_stocks()


def _job_sync_prices():
    from app.scripts.sync_prices_stocks import get_price_stock

    return get_price_stock()


def _job_sync_info():
    from app.scripts.sync_info_stocks import get_info_stock

    return get_info_stock()


def _job_sync_financial():
    from app.scripts.sync_financial_metrics import main

    return main()


def _job_sync_news():
    from app.scripts.sync_news import sync_news

    return sync_news()


def _job_sync_news_watchlist():
    from app.scripts.sync_news_watchlist import sync_watchlist_news

    return sync_watchlist_news()


def _job_sync_events():
    from app.scripts.sync_stock_events import sync_stock_events

    return sync_stock_events()


def _job_price_alerts():
    from app.scripts.check_price_alerts import check_price_alerts

    return check_price_alerts()


def _job_price_alerts_watchlist():
    from app.scripts.check_price_alerts_watchlist import check_price_alerts_watchlist

    return check_price_alerts_watchlist()


def _job_news_notifications():
    from app.scripts.check_news_notifications import run_news_notifications

    return run_news_notifications()


def _job_process_news_queue():
    """ADMIN05A: xử lý hàng đợi thông báo bền vững + dọn dòng cũ."""
    from app.services.news_notify_queue import (
        process_news_notify_queue,
        prune_news_notify_queue,
    )

    result = process_news_notify_queue(limit=50)
    result["pruned"] = prune_news_notify_queue()
    return result


def _job_retry_push():
    from app.scripts.check_price_alerts import retry_pending_pushes

    return retry_pending_pushes()


def _job_retry_news_notifications():
    from app.scripts.check_news_notifications import retry_news_notifications

    return retry_news_notifications()


def _job_push_receipts():
    from app.scripts.check_push_receipts import check_push_receipts

    return check_push_receipts()


def _job_cleanup_news_logs():
    from app.scripts.check_news_notifications import (
        cleanup_news_push_logs,
        cleanup_news_push_receipts,
    )

    deleted = cleanup_news_push_logs()
    cleared = cleanup_news_push_receipts()
    return {"deleted": deleted, "tickets_cleared": cleared}


def _job_cleanup_sessions(dry_run: bool = False):
    from app.scripts.cleanup_sessions import main as cleanup_main

    argv = ["--dry-run"] if dry_run else []
    outcome = cleanup_main(argv)
    if isinstance(outcome, dict) and outcome.get("exit_code", 0) != 0:
        raise RuntimeError(f"cleanup_sessions exit={outcome.get('exit_code')}")
    return outcome


def _job_collector_retention():
    """ADMIN05B: retention cho bảng vận hành collector (không chạm dữ liệu nghiệp vụ)."""
    from app.db.database import SessionLocal
    from app.services.collector_service import prune_collector_operations

    db = SessionLocal()
    try:
        return prune_collector_operations(db)
    finally:
        db.close()


JOBS: dict[str, Callable[..., object]] = {
    "sync_stocks": _job_sync_stocks,
    "sync_prices": _job_sync_prices,
    "sync_info": _job_sync_info,
    "sync_financial": _job_sync_financial,
    "sync_news": _job_sync_news,
    "sync_news_watchlist": _job_sync_news_watchlist,
    "sync_stock_events": _job_sync_events,
    "price_alerts": _job_price_alerts,
    "price_alerts_watchlist": _job_price_alerts_watchlist,
    "news_notifications": _job_news_notifications,
    "process_news_queue": _job_process_news_queue,
    "retry_push": _job_retry_push,
    "retry_news_notifications": _job_retry_news_notifications,
    "push_receipts": _job_push_receipts,
    "cleanup_news_logs": _job_cleanup_news_logs,
    "cleanup_sessions": _job_cleanup_sessions,
    "collector_retention": _job_collector_retention,
}

SUPPORTS_DRY_RUN = {"cleanup_sessions"}


class JobTimeout(RuntimeError):
    pass


def _run_with_timeout(fn: Callable[[], object], timeout: int) -> object:
    """Chạy fn với timeout tổng thể (POSIX: SIGALRM; Windows: interrupt main)."""
    if timeout <= 0:
        return fn()

    if os.name != "nt" and hasattr(signal, "SIGALRM"):
        def _handler(signum, frame):  # noqa: ANN001
            raise JobTimeout(f"Job vượt quá {timeout}s")

        previous = signal.signal(signal.SIGALRM, _handler)
        signal.alarm(timeout)
        try:
            return fn()
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    # Windows: không có SIGALRM. Dùng timer interrupt; job phải trả quyền định kỳ.
    timer = threading.Timer(timeout, _interrupt_main)
    timer.daemon = True
    timer.start()
    try:
        return fn()
    finally:
        timer.cancel()


def _interrupt_main() -> None:
    import _thread

    _thread.interrupt_main()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", choices=sorted(JOBS), help="Tên job cần chạy")
    parser.add_argument("--lock-dir", default=None, help="Thư mục lock (mặc định theo config)")
    parser.add_argument(
        "--timeout", type=int, default=None, help="Timeout tổng thể (giây)"
    )
    parser.add_argument("--dry-run", action="store_true", help="Chỉ xem trước nếu job hỗ trợ")
    parser.add_argument("--json", action="store_true", help="In kết quả dạng JSON")
    parser.add_argument("--log-level", default="INFO")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    settings = get_settings()
    lock_dir = args.lock_dir or settings.JOB_LOCK_DIR
    timeout = args.timeout or settings.JOB_TIMEOUT_SECONDS

    if args.dry_run and args.job not in SUPPORTS_DRY_RUN:
        logger.error("Job %s không hỗ trợ --dry-run", args.job)
        return EXIT_TIMEOUT_OR_CONFIG

    lock = JobLock(lock_dir, args.job)
    if not lock.acquire():
        logger.warning("SKIPPED_LOCKED job=%s (instance khác đang chạy)", args.job)
        if args.json:
            print(
                json.dumps(
                    {
                        "job": args.job,
                        "status": "skipped_locked",
                        "exit_code": EXIT_SKIPPED_LOCKED,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    },
                    ensure_ascii=False,
                )
            )
        return EXIT_SKIPPED_LOCKED

    started = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    logger.info("START job=%s pid=%s", args.job, os.getpid())
    status = "success"
    error_type = None
    result: object = None
    reporter_records = 0

    try:
        with sync_run(args.job) as reporter:
            job_fn = JOBS[args.job]
            if args.job in SUPPORTS_DRY_RUN:
                result = _run_with_timeout(
                    lambda: job_fn(dry_run=args.dry_run), timeout
                )
            else:
                result = _run_with_timeout(job_fn, timeout)

            if isinstance(result, dict):
                reporter_records = int(
                    result.get("records_affected")
                    or result.get("inserted_or_updated")
                    or result.get("sent")
                    or 0
                )
                reporter.set(
                    records=reporter_records,
                    failed=int(result.get("failed") or 0),
                )
            elif isinstance(result, int):
                reporter_records = result
                reporter.set(records=result)
    except JobTimeout as exc:
        status = "timeout"
        error_type = type(exc).__name__
        logger.error("TIMEOUT job=%s: %s", args.job, exc)
    except KeyboardInterrupt as exc:
        status = "timeout"
        error_type = type(exc).__name__
        logger.error("TIMEOUT/INTERRUPTED job=%s", args.job)
    except Exception as exc:  # noqa: BLE001
        status = "failed"
        error_type = type(exc).__name__
        logger.error("FAILED job=%s: %s", args.job, exc)
        logger.debug("%s", traceback.format_exc())
    finally:
        lock.release()

    duration = round(time.monotonic() - started, 3)
    if status == "success":
        exit_code = EXIT_OK
    elif status == "timeout":
        exit_code = EXIT_TIMEOUT_OR_CONFIG
    else:
        exit_code = EXIT_FAILED

    logger.info(
        "END job=%s status=%s duration_s=%s records=%s error_type=%s",
        args.job,
        status,
        duration,
        reporter_records,
        error_type,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "job": args.job,
                    "status": status,
                    "exit_code": exit_code,
                    "started_at": started_at,
                    "duration_seconds": duration,
                    "records_affected": reporter_records,
                    "error_type": error_type,
                },
                ensure_ascii=False,
            )
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
