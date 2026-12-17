"""Thu thập số liệu monitoring nhẹ (Phase 02D / Task 15).

Không dùng Prometheus/Grafana trên VPS yếu. Chỉ đọc thông tin vận hành cơ bản,
không bao gồm secret/token/dữ liệu người dùng.
"""

from __future__ import annotations

import logging
import os
import shutil
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.cache import get_cache

logger = logging.getLogger(__name__)

MONITORED_SYNC_JOBS = (
    "sync_stocks",
    "sync_prices",
    "sync_info",
    "sync_financial",
    "sync_news",
    "sync_news_watchlist",
    "sync_stock_events",
    "price_alerts",
    "price_alerts_watchlist",
    "news_notifications",
    "cleanup_sessions",
)


def process_memory_bytes() -> int | None:
    """RSS của process hiện tại (POSIX: resource; Windows: ctypes)."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(
                handle, ctypes.byref(counters), counters.cb
            ):
                return int(counters.WorkingSetSize)
            return None
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF)
        return int(usage.ru_maxrss * (1024 if os.uname().sysname == "Linux" else 1))
    except Exception:  # noqa: BLE001
        return None


def disk_usage(path: str = "/") -> dict[str, int] | None:
    try:
        usage = shutil.disk_usage(path)
        return {
            "total_bytes": int(usage.total),
            "used_bytes": int(usage.used),
            "free_bytes": int(usage.free),
            "used_percent": round(usage.used / usage.total * 100, 2)
            if usage.total
            else 0,
        }
    except OSError:
        return None


def cache_monitor() -> dict:
    stats = get_cache().stats()
    data = stats.as_dict()
    data["hit_ratio"] = stats.hit_ratio
    return data


def sync_monitor(db: Session, *, now: datetime | None = None) -> dict:
    current = now or datetime.now(timezone.utc).replace(tzinfo=None)
    result: dict = {"jobs": {}, "last_success": None, "failed_24h": 0}
    try:
        rows = db.execute(
            text(
                "SELECT task_name, MAX(finished_at) AS last_finished, "
                "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed "
                "FROM sync_logs "
                "WHERE started_at >= :cutoff "
                "GROUP BY task_name"
            ),
            {"cutoff": current - timedelta(hours=24)},
        ).mappings().all()
        for row in rows:
            result["jobs"][row["task_name"]] = {
                "last_finished": str(row["last_finished"])
                if row["last_finished"]
                else None,
                "failed_24h": int(row["failed"] or 0),
            }
            result["failed_24h"] += int(row["failed"] or 0)

        last = db.execute(
            text(
                "SELECT task_name, finished_at FROM sync_logs "
                "WHERE status = 'success' AND finished_at IS NOT NULL "
                "ORDER BY finished_at DESC LIMIT 1"
            )
        ).mappings().first()
        if last:
            result["last_success"] = {
                "task_name": last["task_name"],
                "finished_at": str(last["finished_at"]),
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Không đọc được sync_logs: %s", type(exc).__name__)
        db.rollback()
        result["error"] = "sync_logs_unavailable"
    return result


def alert_monitor(db: Session, *, now: datetime | None = None) -> dict:
    current = now or datetime.now(timezone.utc).replace(tzinfo=None)
    result: dict = {"window_hours": 24, "by_status": {}, "total": 0}
    try:
        rows = db.execute(
            text(
                "SELECT COALESCE(push_status, 'unknown') AS status, COUNT(*) AS total "
                "FROM notifications "
                "WHERE created_at >= :cutoff "
                "GROUP BY COALESCE(push_status, 'unknown')"
            ),
            {"cutoff": current - timedelta(hours=24)},
        ).mappings().all()
        for row in rows:
            result["by_status"][row["status"]] = int(row["total"] or 0)
            result["total"] += int(row["total"] or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Không đọc được notifications: %s", type(exc).__name__)
        db.rollback()
        result["error"] = "notifications_unavailable"
    return result


def collect_admin_health(db: Session) -> dict:
    return {
        "status": "ok",
        "time": datetime.now(timezone.utc).isoformat(),
        "cache": cache_monitor(),
        "sync": sync_monitor(db),
        "alerts": alert_monitor(db),
        "process": {"rss_bytes": process_memory_bytes()},
        "disk": disk_usage(os.getenv("STOCKMATE_DISK_PATH", "/")),
    }


__all__ = [
    "MONITORED_SYNC_JOBS",
    "alert_monitor",
    "cache_monitor",
    "collect_admin_health",
    "disk_usage",
    "process_memory_bytes",
    "sync_monitor",
]
