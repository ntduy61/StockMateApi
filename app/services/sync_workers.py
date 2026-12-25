"""Quản lý Sync Worker (ADMIN05B.9).

Worker là tiến trình **độc lập với FastAPI** (``python -m app.scripts.sync_worker``),
kết nối MariaDB qua cùng cấu hình DB. Kiến trúc hỗ trợ VPS Collector từ xa
không có IP public: worker chỉ cần **outbound** tới API/DB được phép; phase này
worker chạy trực tiếp trên VPS chính (1 tiến trình, 1 job nặng tại một thời điểm).

Trạng thái hiệu lực:
- ``DISABLED``: bị Admin tắt.
- ``OFFLINE``: không heartbeat quá ``SYNC_WORKER_HEARTBEAT_TIMEOUT_SECONDS``.
- ``BUSY`` / ``IDLE`` / ``ONLINE``: theo heartbeat thật của tiến trình.
"""

from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.models import User
from app.services.admin_audit import ACTION_WORKER_TOGGLE, record_admin_audit
from app.services.admin_common import AdminActionError, audited_transaction
from app.services.data_sync_common import (
    iso_utc,
    parse_dt,
    parse_json_dict,
    table_columns,
    to_float,
    to_int,
    utcnow,
)

STATUS_ONLINE = "ONLINE"
STATUS_OFFLINE = "OFFLINE"
STATUS_IDLE = "IDLE"
STATUS_BUSY = "BUSY"
STATUS_DISABLED = "DISABLED"

WORKER_STATUSES = (STATUS_ONLINE, STATUS_OFFLINE, STATUS_IDLE, STATUS_BUSY, STATUS_DISABLED)

_COLUMNS = (
    "id, worker_id, name, version, status, enabled, hostname, capabilities, "
    "max_concurrent_jobs, current_job_id, last_heartbeat_at, started_at, last_error, "
    "total_jobs, success_jobs, failed_jobs, created_at"
)

#: Cột tài nguyên/outbox thêm ở migration 0008 (đọc nếu đã tồn tại).
_RESOURCE_COLUMNS = (
    "transport",
    "platform",
    "cpu_percent",
    "memory_percent",
    "mem_used_bytes",
    "mem_total_bytes",
    "disk_percent",
    "disk_free_bytes",
    "disk_total_bytes",
    "load_avg_1m",
    "outbox_pending",
    "outbox_bytes",
    "outbox_dead",
    "last_error_at",
)


def _worker_columns(db: Session) -> str:
    """Danh sách cột đọc được (tương thích DB chưa chạy migration 0008)."""
    from app.services.data_sync_common import table_columns

    available = table_columns(db, "sync_workers")
    extra = [column for column in _RESOURCE_COLUMNS if column in available]
    if not extra:
        return _COLUMNS
    return _COLUMNS + ", " + ", ".join(extra)



def default_worker_id() -> str:
    """Định danh worker mặc định: ``<hostname>-<pid>`` (hoặc ``SYNC_WORKER_ID``)."""
    settings = get_settings()
    configured = str(settings.SYNC_WORKER_ID or "").strip()
    if configured:
        return configured[:64]
    return f"{socket.gethostname()[:40]}-{os.getpid()}"[:64]


def serialize_worker(row: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    settings = get_settings()
    current_time = now or utcnow()
    heartbeat = parse_dt(row.get("last_heartbeat_at"))
    timeout = int(settings.SYNC_WORKER_HEARTBEAT_TIMEOUT_SECONDS)
    enabled = bool(to_int(row.get("enabled"), 1))
    stored = str(row.get("status") or STATUS_OFFLINE)
    if not enabled:
        effective = STATUS_DISABLED
    elif heartbeat is None or heartbeat + timedelta(seconds=timeout) < current_time:
        effective = STATUS_OFFLINE
    elif stored in (STATUS_BUSY, STATUS_IDLE, STATUS_ONLINE):
        effective = stored
    else:
        effective = STATUS_ONLINE
    capabilities = row.get("capabilities")
    if isinstance(capabilities, str):
        try:
            parsed = json.loads(capabilities)
            capabilities_list = [str(item) for item in parsed] if isinstance(parsed, list) else []
        except ValueError:
            capabilities_list = []
    elif isinstance(capabilities, list):
        capabilities_list = [str(item) for item in capabilities]
    else:
        capabilities_list = []
    return {
        "id": int(row["id"]),
        "worker_id": row["worker_id"],
        "name": row.get("name") or row["worker_id"],
        "version": row.get("version"),
        "status": effective,
        "stored_status": stored,
        "enabled": enabled,
        "hostname": row.get("hostname"),
        "transport": row.get("transport") or "db",
        "platform": row.get("platform"),
        "capabilities": capabilities_list,
        "max_concurrent_jobs": to_int(row.get("max_concurrent_jobs"), 1),
        "current_job_id": row.get("current_job_id"),
        "last_heartbeat_at": iso_utc(heartbeat),
        "heartbeat_age_seconds": (
            int((current_time - heartbeat).total_seconds()) if heartbeat else None
        ),
        "started_at": iso_utc(row.get("started_at")),
        "last_error": row.get("last_error"),
        "last_error_at": iso_utc(row.get("last_error_at")),
        "total_jobs": to_int(row.get("total_jobs")),
        "success_jobs": to_int(row.get("success_jobs")),
        "failed_jobs": to_int(row.get("failed_jobs")),
        # Tài nguyên thực tế (heartbeat) — dùng cho trang Quản lý VPS/Worker.
        "resources": {
            "cpu_percent": to_float(row.get("cpu_percent")),
            "memory_percent": to_float(row.get("memory_percent")),
            "mem_used_bytes": to_int(row.get("mem_used_bytes")) or None,
            "mem_total_bytes": to_int(row.get("mem_total_bytes")) or None,
            "disk_percent": to_float(row.get("disk_percent")),
            "disk_free_bytes": to_int(row.get("disk_free_bytes")) or None,
            "disk_total_bytes": to_int(row.get("disk_total_bytes")) or None,
            "load_avg_1m": to_float(row.get("load_avg_1m")),
        },
        "outbox": {
            "pending": to_int(row.get("outbox_pending")),
            "bytes": to_int(row.get("outbox_bytes")),
            "dead": to_int(row.get("outbox_dead")),
        },
    }

def register_worker(
    db: Session,
    *,
    worker_id: str,
    name: str | None = None,
    version: str | None = None,
    capabilities: list[str] | None = None,
    max_concurrent: int | None = None,
    hostname: str | None = None,
    transport: str | None = None,
    platform: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Đăng ký (upsert) worker + đánh dấu ONLINE/IDLE (không bật lại worker bị tắt)."""
    settings = get_settings()
    current_time = now or utcnow()
    caps_json = json.dumps(list(capabilities or []), ensure_ascii=False)
    concurrency = int(max_concurrent or settings.SYNC_MAX_CONCURRENT_JOBS)
    host = (hostname or socket.gethostname())[:128]
    resolved_transport = str(transport or settings.SYNC_WORKER_TRANSPORT or "db")[:16]
    resolved_platform = (platform or "")[:32] or None
    columns = table_columns(db, "sync_workers")
    existing = db.execute(
        text("SELECT id, enabled FROM sync_workers WHERE worker_id = :worker_id"),
        {"worker_id": worker_id},
    ).mappings().first()
    try:
        if existing is None:
            insert_columns = [
                "worker_id",
                "name",
                "version",
                "status",
                "enabled",
                "hostname",
                "capabilities",
                "max_concurrent_jobs",
                "last_heartbeat_at",
                "started_at",
                "created_at",
                "updated_at",
            ]
            values = [
                ":worker_id",
                ":name",
                ":version",
                "'IDLE'",
                "1",
                ":hostname",
                ":capabilities",
                ":max_concurrent",
                ":now",
                ":now",
                ":now",
                ":now",
            ]
            params: dict[str, Any] = {
                "worker_id": worker_id[:64],
                "name": (name or worker_id)[:100],
                "version": (version or "")[:32] or None,
                "hostname": host,
                "capabilities": caps_json,
                "max_concurrent": concurrency,
                "now": current_time,
            }
            if "transport" in columns:
                insert_columns.append("transport")
                values.append(":transport")
                params["transport"] = resolved_transport
            if "platform" in columns:
                insert_columns.append("platform")
                values.append(":platform")
                params["platform"] = resolved_platform
            db.execute(
                text(
                    f"INSERT INTO sync_workers ({', '.join(insert_columns)}) "
                    f"VALUES ({', '.join(values)})"
                ),
                params,
            )
        else:
            sets = [
                "name = COALESCE(:name, name)",
                "version = :version",
                "hostname = :hostname",
                "capabilities = :capabilities",
                "max_concurrent_jobs = :max_concurrent",
                "status = CASE WHEN enabled = 1 THEN 'IDLE' ELSE 'DISABLED' END",
                "last_heartbeat_at = :now",
                "started_at = :now",
                "last_error = NULL",
                "updated_at = :now",
            ]
            params = {
                "name": (name or None) and str(name)[:100],
                "version": (version or "")[:32] or None,
                "hostname": host,
                "capabilities": caps_json,
                "max_concurrent": concurrency,
                "now": current_time,
                "worker_id": worker_id[:64],
            }
            if "transport" in columns:
                sets.append("transport = :transport")
                params["transport"] = resolved_transport
            if "platform" in columns:
                sets.append("platform = :platform")
                params["platform"] = resolved_platform
            db.execute(
                text(
                    f"UPDATE sync_workers SET {', '.join(sets)} WHERE worker_id = :worker_id"
                ),
                params,
            )
        db.commit()
    except IntegrityError:
        db.rollback()
    except SQLAlchemyError as exc:  # noqa: BLE001
        db.rollback()
        raise AdminActionError(503, "Không ghi được thông tin Worker vào database.") from exc
    row = db.execute(
        text(f"SELECT {_worker_columns(db)} FROM sync_workers WHERE worker_id = :worker_id"),
        {"worker_id": worker_id[:64]},
    ).mappings().first()
    return serialize_worker(dict(row), now=current_time) if row else {}


def worker_heartbeat(
    db: Session,
    *,
    worker_id: str,
    status: str | None = None,
    current_job_id: int | None | str = "keep",
    resources: dict[str, Any] | None = None,
    outbox: dict[str, Any] | None = None,
    last_error: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Heartbeat tiến trình worker — trả trạng thái ``enabled`` để worker tự dừng.

    ADMIN05C: nhận thêm số liệu tài nguyên (CPU/RAM/disk/load) + trạng thái SQLite
    outbox để Admin hiển thị tình trạng thật của VPS Collector.
    """
    current_time = now or utcnow()
    row = db.execute(
        text("SELECT id, enabled FROM sync_workers WHERE worker_id = :worker_id"),
        {"worker_id": worker_id},
    ).mappings().first()
    if row is None:
        return None
    sets = ["last_heartbeat_at = :now", "updated_at = :now"]
    params: dict[str, Any] = {"now": current_time, "id": int(row["id"])}
    if status is not None:
        sets.append("status = :status")
        params["status"] = status
    if current_job_id != "keep":
        sets.append("current_job_id = :job_id")
        params["job_id"] = current_job_id
    if last_error is not None:
        sets.append("last_error = :last_error")
        params["last_error"] = str(last_error)[:255] or None
        if "last_error_at" in table_columns(db, "sync_workers"):
            sets.append("last_error_at = :now")
    if resources:
        resource_map = {
            "cpu_percent": to_float(resources.get("cpu_percent")),
            "memory_percent": to_float(resources.get("memory_percent")),
            "mem_used_bytes": resources.get("mem_used_bytes"),
            "mem_total_bytes": resources.get("mem_total_bytes"),
            "disk_percent": to_float(resources.get("disk_percent")),
            "disk_free_bytes": resources.get("disk_free_bytes"),
            "disk_total_bytes": resources.get("disk_total_bytes"),
            "load_avg_1m": to_float(resources.get("load_avg_1m")),
        }
        for column, value in resource_map.items():
            if value is None:
                continue
            sets.append(f"{column} = :{column}")
            params[column] = value
    if outbox:
        for column in ("outbox_pending", "outbox_bytes", "outbox_dead"):
            value = outbox.get(column.replace("outbox_", ""))
            if value is None:
                continue
            sets.append(f"{column} = :{column}")
            params[column] = to_int(value)
    try:
        available = table_columns(db, "sync_workers")
        allowed_sets = []
        used_params = {"now": params["now"], "id": params["id"]}
        for clause in sets:
            head = clause.split("=", 1)[0].strip()
            if head in available:
                allowed_sets.append(clause)
        for key, value in params.items():
            if key in ("now", "id"):
                continue
            if f":{key}" in " ".join(allowed_sets):
                used_params[key] = value
        db.execute(
            text(f"UPDATE sync_workers SET {', '.join(allowed_sets)} WHERE id = :id"),
            used_params,
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
    return {"enabled": bool(to_int(row.get("enabled"), 1))}


def mark_worker_offline(db: Session, worker_id: str) -> None:
    try:
        db.execute(
            text(
                "UPDATE sync_workers SET status = 'OFFLINE', current_job_id = NULL, "
                "updated_at = :now WHERE worker_id = :worker_id AND enabled = 1"
            ),
            {"now": utcnow(), "worker_id": worker_id[:64]},
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()


def increment_worker_counters(db: Session, worker_id: str, *, success: bool) -> None:
    try:
        db.execute(
            text(
                "UPDATE sync_workers SET total_jobs = total_jobs + 1, "
                "success_jobs = success_jobs + :succ, failed_jobs = failed_jobs + :fail, "
                "updated_at = :now WHERE worker_id = :worker_id"
            ),
            {
                "succ": 1 if success else 0,
                "fail": 0 if success else 1,
                "now": utcnow(),
                "worker_id": worker_id[:64],
            },
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()

def list_workers(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """Danh sách worker + đếm theo trạng thái hiệu lực (heartbeat thật)."""
    from app.services.data_sync_common import table_exists

    if not table_exists(db, "sync_workers"):
        return {
            "workers": [],
            "items": [],
            "total": 0,
            "online": 0,
            "idle": 0,
            "busy": 0,
            "disabled": 0,
            "generated_at": iso_utc(now or utcnow()),
        }
    current_time = now or utcnow()
    rows = db.execute(
        text(f"SELECT {_worker_columns(db)} FROM sync_workers ORDER BY worker_id ASC")
    ).mappings().all()
    workers = [serialize_worker(dict(row), now=current_time) for row in rows]
    return {
        "workers": workers,
        "items": [
            {
                "worker_id": w["worker_id"],
                "name": w["name"],
                "status": w["status"],
                "current_job_id": w["current_job_id"],
                "last_heartbeat_at": w["last_heartbeat_at"],
            }
            for w in workers
        ],
        "total": len(workers),
        "online": sum(1 for w in workers if w["status"] in (STATUS_ONLINE, STATUS_IDLE, STATUS_BUSY)),
        "idle": sum(1 for w in workers if w["status"] == STATUS_IDLE),
        "busy": sum(1 for w in workers if w["status"] == STATUS_BUSY),
        "disabled": sum(1 for w in workers if w["status"] == STATUS_DISABLED),
        "generated_at": iso_utc(current_time),
    }


def get_worker(db: Session, worker_ref: int | str) -> dict[str, Any]:
    """Chi tiết worker theo id (số) hoặc ``worker_id`` (chuỗi)."""
    from app.services.data_sync_common import table_exists

    if not table_exists(db, "sync_workers"):
        raise AdminActionError(404, "Không tìm thấy Worker.")
    row = None
    if isinstance(worker_ref, int) or str(worker_ref).isdigit():
        row = db.execute(
            text(f"SELECT {_worker_columns(db)} FROM sync_workers WHERE id = :ref"),
            {"ref": int(worker_ref)},
        ).mappings().first()
    if row is None:
        row = db.execute(
            text(f"SELECT {_worker_columns(db)} FROM sync_workers WHERE worker_id = :ref"),
            {"ref": str(worker_ref)},
        ).mappings().first()
    if row is None:
        raise AdminActionError(404, "Không tìm thấy Worker.")
    payload = serialize_worker(dict(row))
    payload["recent_jobs"] = []
    if table_exists(db, "sync_jobs"):
        from app.services.sync_jobs import serialize_job

        recent = db.execute(
            text(
                "SELECT id, job_type, source_code, status, scope_type, scope_value, "
                "priority, created_by_username, schedule_id, parent_job_id, total_items, "
                "processed_items, success_items, failed_items, skipped_items, "
                "records_updated, progress_percent, retry_count, max_retries, worker_id, "
                "lease_expires_at, heartbeat_at, cancel_requested, error_message, "
                "created_at, started_at, finished_at, updated_at "
                "FROM sync_jobs WHERE worker_id = :worker_id ORDER BY id DESC LIMIT 10"
            ),
            {"worker_id": payload["worker_id"]},
        ).mappings().all()
        payload["recent_jobs"] = [serialize_job(dict(item)) for item in recent]
    return payload


def toggle_worker(
    db: Session,
    *,
    admin: User,
    worker_ref: int | str,
    enabled: bool | None = None,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Bật/tắt Worker (worker bị tắt sẽ tự dừng ở tick heartbeat kế tiếp)."""
    worker = get_worker(db, worker_ref)
    target = (not worker["enabled"]) if enabled is None else bool(enabled)
    now = utcnow()
    with audited_transaction(db):
        db.execute(
            text(
                "UPDATE sync_workers SET enabled = :enabled, "
                "status = CASE WHEN :enabled = 1 THEN 'IDLE' ELSE 'DISABLED' END, "
                "current_job_id = CASE WHEN :enabled = 1 THEN current_job_id ELSE NULL END, "
                "updated_at = :now WHERE id = :id"
            ),
            {"enabled": 1 if target else 0, "now": now, "id": int(worker["id"])},
        )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_WORKER_TOGGLE,
            target_username=f"sync_worker:{worker['worker_id']}",
            metadata={"worker_id": worker["worker_id"], "enabled": target},
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    return {"ok": True, "worker": get_worker(db, int(worker["id"]))}


__all__ = [
    "STATUS_BUSY",
    "STATUS_DISABLED",
    "STATUS_IDLE",
    "STATUS_OFFLINE",
    "STATUS_ONLINE",
    "WORKER_STATUSES",
    "default_worker_id",
    "get_worker",
    "increment_worker_counters",
    "list_workers",
    "mark_worker_offline",
    "register_worker",
    "serialize_worker",
    "toggle_worker",
    "worker_heartbeat",
]
