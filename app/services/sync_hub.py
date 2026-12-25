"""Trung tâm điều phối đồng bộ thống nhất (ADMIN05C).

Một nơi duy nhất cho: scheduler lịch (cron + lịch Collector cũ), khóa chống
chạy trùng giữa cron/worker/Collector, và số liệu tổng quan gộp 2 hệ thống
(``sync_jobs`` mới + ``collector_jobs`` cũ) để Admin chỉ có **một** trung tâm.

Nguyên tắc:
- **Không xoá** bảng/endpoint cũ: ``collector_jobs``/``collector_task_schedules``
  vẫn đọc được; chỉ **không tạo job theo lịch** khi scheduler thống nhất bật.
- **Một khóa scheduler** trong DB (``sync_control_locks``) ⇒ 2 VPS/2 worker/
  cron không thể cùng tạo job.
- Không phụ thuộc FastAPI (worker/cron gọi trực tiếp).
"""

from __future__ import annotations

import logging
import socket
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services import data_sources, sync_control, sync_jobs, sync_scheduler
from app.services import data_sync_catalog as catalog
from app.services.data_sync_common import (
    iso_utc,
    parse_dt,
    table_exists,
    to_int,
    utcnow,
)

logger = logging.getLogger(__name__)

#: Tên khóa scheduler dùng chung (DB-level, hết hạn tự động).
SCHEDULER_LOCK = "sync_scheduler"

#: job_type của Collector cũ → job_type của job engine thống nhất.
LEGACY_TASK_JOB_TYPES: dict[str, str] = {
    "prices": "prices",
    "news": "news",
    "company_profile": "company_profile",
    "events": "events",
    "financial_indicators": "financial_indicators",
}


def scheduler_owner() -> str:
    """Định danh tiến trình giữ khóa scheduler (hostname + pid)."""
    import os

    return f"{socket.gethostname()[:40]}-{os.getpid()}"[:128]


def legacy_scheduler_suppressed() -> bool:
    """Collector cũ có bị tắt tạo job theo lịch không (scheduler thống nhất sở hữu)."""
    settings = get_settings()
    return not bool(settings.SYNC_LEGACY_COLLECTOR_SCHEDULER_ENABLED)


def legacy_bridge_active() -> bool:
    """Cầu nối lịch Collector cũ → sync_jobs có đang bật không (1 chủ sở hữu duy nhất)."""
    settings = get_settings()
    return bool(
        settings.SYNC_LEGACY_BRIDGE_ENABLED
        and not settings.SYNC_LEGACY_COLLECTOR_SCHEDULER_ENABLED
    )


def seed_all(db: Session) -> None:
    """Nạp danh mục nguồn dữ liệu (idempotent) — dùng khi worker/scheduler khởi động."""
    try:
        data_sources.ensure_seeded(db)
    except Exception:  # noqa: BLE001 — bảng chưa migrate
        logger.debug("Chưa nạp được danh mục nguồn dữ liệu")


def run_legacy_collector_schedules(
    db: Session, *, now: datetime | None = None, max_tasks: int = 5
) -> list[dict[str, Any]]:
    """Cầu nối ``collector_task_schedules`` (ADMIN05B cũ) → job engine thống nhất.

    Chỉ tạo job khi **không** có job cùng loại đang chờ/chạy (dedupe của job
    engine) và job gần nhất đã quá ``interval_minutes``. Không sửa bảng cũ.
    """
    settings = get_settings()
    if not legacy_bridge_active():
        return []
    if not table_exists(db, "collector_task_schedules"):
        return []
    from app.services import collector_service

    current = (now or utcnow()).replace(tzinfo=None)
    schedules = collector_service.get_task_schedules(db)
    results: list[dict[str, Any]] = []
    ordered = sorted(
        schedules.items(), key=lambda item: (int(item[1].get("priority") or 100), item[0])
    )
    for task_name, schedule in ordered:
        if len(results) >= max(1, int(max_tasks)):
            break
        job_type = LEGACY_TASK_JOB_TYPES.get(str(task_name))
        if job_type is None or job_type not in catalog.JOB_TYPES:
            continue
        if not schedule.get("enabled") or int(schedule.get("interval_minutes") or 0) <= 0:
            continue
        if not collector_service.is_schedule_active(schedule, now=current):
            continue
        latest = db.execute(
            text(
                "SELECT created_at FROM sync_jobs WHERE job_type = :jt "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"jt": job_type},
        ).first()
        latest_at = parse_dt(latest[0]) if latest else None
        interval = timedelta(minutes=int(schedule.get("interval_minutes") or 0))
        if latest_at is not None and (current - latest_at) < interval:
            continue
        granularity = str((catalog.JOB_TYPES.get(job_type) or {}).get("granularity") or "")
        if sync_jobs.find_active_overlap(db, job_type, [], granularity) is not None:
            continue
        if sync_jobs.find_collector_queue_overlap(db, job_type) is not None:
            continue
        try:
            job = sync_jobs.create_job(
                db,
                job_type=job_type,
                options={
                    "only_new": True,
                    "delay_ms": int(settings.SYNC_DEFAULT_DELAY_MS),
                    "retries": int(settings.SYNC_JOB_MAX_RETRIES),
                    "priority": int(schedule.get("priority") or 100),
                },
                created_by_username="legacy_scheduler",
                confirm_all=True,
                require_confirmation=False,
                check_cron=True,
                dedupe=True,
            )
        except Exception as exc:  # noqa: BLE001 — AdminActionError hoặc lỗi DB
            db.rollback()
            detail = getattr(exc, "detail", None) or str(exc)
            logger.info("Bỏ qua lịch Collector cũ %s: %s", task_name, detail)
            results.append(
                {
                    "task": str(task_name),
                    "job_id": None,
                    "status": "SKIPPED",
                    "detail": str(detail)[:200],
                }
            )
            continue
        results.append(
            {"task": str(task_name), "job_id": int(job["id"]), "status": "CREATED"}
        )
    return results


def run_unified_scheduler(
    db: Session,
    *,
    owner: str | None = None,
    now: datetime | None = None,
    include_cron: bool = True,
    include_legacy: bool = True,
) -> dict[str, Any]:
    """Chạy 1 lượt scheduler thống nhất (chỉ 1 tiến trình thắng nhờ khóa DB)."""
    settings = get_settings()
    lock_owner = owner or scheduler_owner()
    current = (now or utcnow()).replace(tzinfo=None)
    summary: dict[str, Any] = {
        "owner": lock_owner,
        "acquired": False,
        "cron_schedules": [],
        "legacy_tasks": [],
        "generated_at": iso_utc(current),
    }
    if not settings.SYNC_UNIFIED_SCHEDULER_ENABLED:
        summary["skipped"] = "unified_scheduler_disabled"
        return summary
    acquired = sync_control.acquire_lock(
        db,
        SCHEDULER_LOCK,
        lock_owner,
        ttl_seconds=int(settings.SYNC_SCHEDULER_LEASE_SECONDS),
        notes="unified sync scheduler",
        now=current,
    )
    if not acquired:
        summary["skipped"] = "lock_held"
        summary["holder"] = sync_control.lock_holder(db, SCHEDULER_LOCK, now=current)
        return summary
    summary["acquired"] = True
    try:
        if include_cron and table_exists(db, "sync_schedules"):
            try:
                summary["cron_schedules"] = sync_scheduler.run_due_schedules(
                    db, now=current
                )
            except SQLAlchemyError:
                db.rollback()
                logger.exception("Lỗi chạy lịch cron đồng bộ")
        if include_legacy:
            try:
                summary["legacy_tasks"] = run_legacy_collector_schedules(db, now=current)
            except SQLAlchemyError:
                db.rollback()
                logger.exception("Lỗi cầu nối lịch Collector cũ")
    finally:
        sync_control.release_lock(db, SCHEDULER_LOCK, lock_owner)
    summary["created_jobs"] = sum(
        1
        for item in list(summary["cron_schedules"]) + list(summary["legacy_tasks"])
        if item.get("status") == "CREATED"
    )
    return summary


def get_unified_overview(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """Số liệu gộp cho **một** trung tâm đồng bộ trên Admin (chỉ đọc)."""
    settings = get_settings()
    current = (now or utcnow()).replace(tzinfo=None)
    try:
        dashboard = sync_jobs.get_dashboard(db, now=current)
    except Exception as exc:  # noqa: BLE001 — DB chưa migrate 0007
        logger.info("Chưa đọc được dashboard đồng bộ: %s", type(exc).__name__)
        dashboard = {"error": getattr(exc, "detail", None) or str(exc)}

    legacy: dict[str, Any] = {
        "available": table_exists(db, "collector_jobs"),
        "queued": 0,
        "leased": 0,
        "active_jobs": [],
        "scheduler_suppressed": legacy_scheduler_suppressed(),
    }
    if legacy["available"]:
        for status, total in db.execute(
            text("SELECT status, COUNT(*) FROM collector_jobs GROUP BY status")
        ).all():
            key = str(status)
            if key == "queued":
                legacy["queued"] = int(total)
            elif key == "leased":
                legacy["leased"] = int(total)
        rows = db.execute(
            text(
                "SELECT id, job_type, status, collector_id, priority, attempts, "
                "lease_expires_at, progress_current, progress_total, created_at "
                "FROM collector_jobs WHERE status IN ('queued', 'leased') "
                "ORDER BY priority ASC, id ASC LIMIT 10"
            )
        ).mappings().all()
        legacy["active_jobs"] = [
            {
                "id": int(row["id"]),
                "job_type": row["job_type"],
                "status": row["status"],
                "collector_id": row["collector_id"],
                "priority": to_int(row.get("priority"), 100),
                "attempts": to_int(row.get("attempts")),
                "lease_expires_at": iso_utc(row.get("lease_expires_at")),
                "progress": {
                    "current": to_int(row.get("progress_current")),
                    "total": to_int(row.get("progress_total")),
                },
                "created_at": iso_utc(row.get("created_at")),
            }
            for row in rows
        ]

    collectors: list[dict[str, Any]] = []
    if table_exists(db, "collector_heartbeats"):
        from app.services import admin_sync

        try:
            collectors = admin_sync.get_sync_collectors(db).get("collectors", [])
        except Exception:  # noqa: BLE001
            collectors = []

    cron_schedules: list[dict[str, Any]] = []
    if table_exists(db, "sync_schedules"):
        try:
            cron_schedules = sync_scheduler.list_schedules(db).get("schedules", [])
        except Exception:  # noqa: BLE001
            cron_schedules = []

    return {
        "generated_at": iso_utc(current),
        "engine": dashboard,
        "legacy_collector_queue": legacy,
        "collectors": collectors,
        "schedules": {"cron": cron_schedules},
        "scheduler": {
            "unified_enabled": bool(settings.SYNC_UNIFIED_SCHEDULER_ENABLED),
            "legacy_bridge_enabled": legacy_bridge_active(),
            "legacy_collector_scheduler_enabled": bool(
                settings.SYNC_LEGACY_COLLECTOR_SCHEDULER_ENABLED
            ),
            "lock_holder": sync_control.lock_holder(db, SCHEDULER_LOCK, now=current),
            "lease_seconds": int(settings.SYNC_SCHEDULER_LEASE_SECONDS),
        },
    }


__all__ = [
    "LEGACY_TASK_JOB_TYPES",
    "SCHEDULER_LOCK",
    "get_unified_overview",
    "legacy_bridge_active",
    "legacy_scheduler_suppressed",
    "run_legacy_collector_schedules",
    "run_unified_scheduler",
    "scheduler_owner",
    "seed_all",
]

