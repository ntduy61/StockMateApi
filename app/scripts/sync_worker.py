"""Sync Worker độc lập với FastAPI (ADMIN05B.3 / 05B.9).

    python -m app.scripts.sync_worker            # chạy nền liên tục
    python -m app.scripts.sync_worker --once     # 1 lượt rồi thoát (cron/systemd)
    python -m app.scripts.sync_worker --recover-only

Worker: đăng ký ``sync_workers`` (heartbeat), phục hồi job mồ côi, chạy lịch đến
hạn, claim job nguyên tử, thực thi qua ``sync_engine.execute_job``, dọn retention
định kỳ. SIGINT/SIGTERM chỉ đặt cờ — kết thúc đơn vị hiện tại rồi thoát an toàn
(không kill process, không cắt ngang request). Không chứa/ghi secret.
"""

from __future__ import annotations

import argparse
import logging
import signal
import socket
import time
from typing import Any, Callable

from app.core.config import get_settings
from app.services import (
    data_sources,
    sync_engine,
    sync_hub,
    sync_jobs,
    sync_resources,
    sync_workers,
)
from app.services.data_providers import list_providers
from app.services.data_sync_common import utcnow

VERSION = "1.1.0"
logger = logging.getLogger("stockmate.sync_worker")


def _capabilities() -> list[str]:
    """Loại dữ liệu worker này được phép nhận.

    Mặc định = mọi capability của provider đã đăng ký (VPS chính chạy được cả
    vnstock/pandas). Có ``SYNC_WORKER_CAPABILITIES`` ⇒ chỉ nhận đúng danh sách
    đó (dùng cho VPS Collector 512 MB chỉ chạy CafeF nhẹ).
    """
    settings = get_settings()
    configured = [
        item.strip()
        for item in str(settings.SYNC_WORKER_CAPABILITIES or "").split(",")
        if item.strip()
    ]
    if configured:
        return sorted(set(configured))
    caps: set[str] = set()
    for provider in list_providers().values():
        caps.update(provider.capabilities)
    return sorted(caps)


def run_worker(
    *,
    worker_id: str | None = None,
    once: bool = False,
    poll_interval: int | None = None,
    max_jobs: int | None = None,
    scheduler: bool = True,
    recover_only: bool = False,
    session_factory: Callable[[], Any] | None = None,
    now_fn: Callable[[], Any] = utcnow,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    stop_check: Callable[[], bool] | None = None,
    register: bool = True,
) -> dict[str, Any]:
    """Vòng lặp worker (tách khỏi CLI để test in-process)."""
    if session_factory is None:
        from app.db.database import SessionLocal

        session_factory = SessionLocal
    settings = get_settings()
    resolved_worker_id = str(
        worker_id or settings.SYNC_WORKER_ID or sync_workers.default_worker_id()
    )[:64]
    poll = max(1, int(poll_interval or settings.SYNC_WORKER_POLL_SECONDS))
    capabilities = _capabilities()
    stats: dict[str, Any] = {
        "worker_id": resolved_worker_id,
        "jobs_run": 0,
        "jobs_succeeded": 0,
        "jobs_failed": 0,
        "recovered": 0,
        "schedule_jobs": 0,
        "pruned_jobs": 0,
    }

    boot = session_factory()
    try:
        data_sources.ensure_seeded(boot)
        if register:
            sync_workers.register_worker(
                boot,
                worker_id=resolved_worker_id,
                name=f"Sync Worker {socket.gethostname()}"[:100],
                version=VERSION,
                capabilities=capabilities,
                max_concurrent=int(settings.SYNC_MAX_CONCURRENT_JOBS),
                hostname=socket.gethostname(),
                transport=str(settings.SYNC_WORKER_TRANSPORT or "db"),
                platform=sync_resources.platform_label(),
                now=now_fn(),
            )
    finally:
        boot.close()

    last_prune = 0.0
    iteration = 0
    exit_reason = "completed"
    while True:
        iteration += 1
        claimed: dict[str, Any] | None = None
        db = session_factory()
        try:
            heartbeat = sync_workers.worker_heartbeat(
                db,
                worker_id=resolved_worker_id,
                status="IDLE",
                current_job_id=None,
                resources=sync_resources.system_resources(),
                now=now_fn(),
            )
            if heartbeat is not None and not heartbeat.get("enabled"):
                exit_reason = "disabled"
                break
            recovered = sync_jobs.recover_stale_jobs(db, now=now_fn())
            stats["recovered"] += len(recovered)
            if scheduler and settings.SYNC_SCHEDULER_ENABLED:
                # ADMIN05C: MỘT scheduler duy nhất (khóa DB) — gồm lịch cron mới
                # và cầu nối lịch Collector cũ (không tạo job trùng).
                summary = sync_hub.run_unified_scheduler(
                    db, owner=resolved_worker_id, now=now_fn()
                )
                stats["schedule_jobs"] += int(summary.get("created_jobs") or 0)
                if summary.get("cron_schedules") or summary.get("legacy_tasks"):
                    stats["last_scheduler_run"] = summary
            if clock() - last_prune >= 3600 or iteration == 1:
                pruned = sync_jobs.prune_history(db, now=now_fn())
                stats["pruned_jobs"] += int(pruned.get("deleted_jobs") or 0)
                last_prune = clock()
            if not recover_only:
                claimed = sync_jobs.claim_job(
                    db,
                    worker_id=resolved_worker_id,
                    lease_seconds=int(settings.SYNC_WORKER_LEASE_SECONDS),
                    max_concurrent=int(settings.SYNC_MAX_CONCURRENT_JOBS),
                    capabilities=capabilities,
                    now=now_fn(),
                )
        finally:
            db.close()

        if claimed is not None:
            final_status = sync_engine.execute_job(
                session_factory,
                int(claimed["job_id"]),
                resolved_worker_id,
                str(claimed["lease_token"]),
                now_fn=now_fn,
                sleep_fn=sleep_fn,
                clock=clock,
                settings_obj=settings,
            )
            stats["jobs_run"] += 1
            if final_status in ("SUCCESS", "PARTIAL_SUCCESS"):
                stats["jobs_succeeded"] += 1
            else:
                stats["jobs_failed"] += 1
            idle = session_factory()
            try:
                sync_workers.worker_heartbeat(
                    idle,
                    worker_id=resolved_worker_id,
                    status="IDLE",
                    current_job_id=None,
                    resources=sync_resources.system_resources(),
                    now=now_fn(),
                )
            finally:
                idle.close()

        if once:
            break
        if max_jobs is not None and stats["jobs_run"] >= max_jobs:
            break
        if stop_check is not None and stop_check():
            exit_reason = "stopped"
            break
        if claimed is None:
            sleep_fn(float(poll))
        elif max_jobs is None:
            sleep_fn(0.2)

    offline = session_factory()
    try:
        sync_workers.mark_worker_offline(offline, resolved_worker_id)
    finally:
        offline.close()
    stats["exit_reason"] = exit_reason
    return stats

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="StockMate Sync Worker (ADMIN05B)")
    parser.add_argument("--worker-id", default=None, help="Định danh worker (mặc định theo config/hostname)")
    parser.add_argument("--once", action="store_true", help="Chạy 1 lượt rồi thoát")
    parser.add_argument("--poll-interval", type=int, default=None, help="Giây giữa 2 lần poll khi rảnh")
    parser.add_argument("--max-jobs", type=int, default=None, help="Dừng sau khi chạy xong N job")
    parser.add_argument("--no-scheduler", action="store_true", help="Không chạy lịch đồng bộ trong worker")
    parser.add_argument("--recover-only", action="store_true", help="Chỉ phục hồi job mồ côi rồi thoát")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--version", action="store_true", help="In phiên bản rồi thoát")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.version:
        print(f"stockmate-sync-worker {VERSION}")
        return 0
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    stop_flag = {"requested": False}

    def _request_stop(signum: int, _frame: Any) -> None:  # noqa: ANN001
        stop_flag["requested"] = True
        logger.info("Nhận tín hiệu %s — sẽ dừng sau khi xong đơn vị hiện tại.", signum)

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _request_stop)
            except (ValueError, OSError):  # môi trường không cho đăng ký signal
                pass

    try:
        stats = run_worker(
            worker_id=args.worker_id,
            once=bool(args.once or args.recover_only),
            poll_interval=args.poll_interval,
            max_jobs=args.max_jobs,
            scheduler=not args.no_scheduler,
            recover_only=bool(args.recover_only),
            stop_check=lambda: stop_flag["requested"],
        )
    except Exception as exc:  # noqa: BLE001 — trả exit code rõ ràng cho systemd
        logger.exception("Sync worker dừng do lỗi: %s", type(exc).__name__)
        return 1
    logger.info(
        "Sync worker kết thúc: worker_id=%s jobs_run=%s ok=%s failed=%s recovered=%s reason=%s",
        stats.get("worker_id"),
        stats.get("jobs_run"),
        stats.get("jobs_succeeded"),
        stats.get("jobs_failed"),
        stats.get("recovered"),
        stats.get("exit_reason"),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["VERSION", "build_parser", "main", "run_worker"]