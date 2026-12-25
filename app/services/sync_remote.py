"""Remote Sync Worker — VPS Collector gọi HTTPS + HMAC (ADMIN05C / TASK 03).

Server-side của transport API cho job engine thống nhất. Worker ở VPS Collector
(RAM 512 MB, không có Public IP) chỉ cần **outbound** HTTPS 443 tới API chính:

1. ``register``       — đăng ký worker + capability (worker_id = collector_id).
2. ``heartbeat``      — nhịp sống + tài nguyên CPU/RAM/disk + outbox SQLite.
3. ``claim``          — nhận job theo capability (1 job nặng/VPS mặc định).
4. ``renew_lease``    — gia hạn lease khi job chạy lâu (chống lease hết hạn).
5. ``report_progress``— tiến độ + checkpoint + nhận cờ hủy.
6. ``submit_result``  — **idempotent** ingest kết quả (fencing theo lease token).

An toàn: mọi kiểm tra lease dùng ``lease_token``; worker cũ gửi kết quả muộn
sau khi worker mới đã nhận ⇒ 409 ``stale_lease`` và **không ghi gì**. Không
endpoint nào nhận SQL/shell; dữ liệu thô vẫn đi qua ``/api/collector/*`` hiện có.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services import sync_jobs, sync_workers
from app.services import data_sync_catalog as catalog
from app.services.data_sync_common import iso_utc, parse_dt, table_exists, to_int, utcnow

logger = logging.getLogger(__name__)


class RemoteWorkerError(Exception):
    """Lỗi nghiệp vụ trả về cho worker qua HTTP (message an toàn, không secret)."""

    def __init__(self, message: str, *, status_code: int = 400, code: str = "error") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _require_tables(db: Session) -> None:
    if not table_exists(db, "sync_jobs") or not table_exists(db, "sync_workers"):
        raise RemoteWorkerError(
            "Job engine chưa được khởi tạo (thiếu migration 0007/0008).",
            status_code=503,
            code="migration_missing",
        )


def _worker_row(db: Session, worker_id: str) -> dict[str, Any] | None:
    if not table_exists(db, "sync_workers"):
        return None
    row = db.execute(
        text(
            "SELECT id, worker_id, enabled, capabilities, max_concurrent_jobs "
            "FROM sync_workers WHERE worker_id = :wid"
        ),
        {"wid": worker_id[:64]},
    ).mappings().first()
    return dict(row) if row else None


def capabilities_from_row(row: dict[str, Any] | None) -> list[str]:
    """Đọc capability đã lưu (JSON list) của worker."""
    raw = (row or {}).get("capabilities")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    return []


def _as_dict(payload: Any) -> dict[str, Any] | None:
    if payload is None:
        return None
    if hasattr(payload, "model_dump"):
        return payload.model_dump(exclude_none=True)
    return dict(payload) if isinstance(payload, dict) else None


def register_worker(db: Session, worker_id: str, payload: Any) -> dict[str, Any]:
    """Đăng ký worker qua API (upsert). Không bật lại worker bị Admin tắt."""
    _require_tables(db)
    settings = get_settings()
    capabilities = [
        str(item).strip()
        for item in (getattr(payload, "capabilities", None) or [])
        if str(item).strip()
    ]
    worker = sync_workers.register_worker(
        db,
        worker_id=worker_id,
        name=getattr(payload, "name", None),
        version=getattr(payload, "version", None),
        capabilities=capabilities,
        max_concurrent=int(getattr(payload, "max_concurrent", 1) or 1),
        transport="api",
        platform=getattr(payload, "platform", None),
    )
    resources = _as_dict(getattr(payload, "resources", None))
    outbox = _as_dict(getattr(payload, "outbox", None))
    if resources or outbox:
        sync_workers.worker_heartbeat(
            db, worker_id=worker_id, status="IDLE", resources=resources, outbox=outbox
        )
    return {
        "ok": True,
        "worker": worker,
        "server_time": iso_utc(utcnow()),
        "lease_seconds": int(settings.SYNC_WORKER_LEASE_SECONDS),
        "heartbeat_interval_seconds": int(settings.SYNC_WORKER_HEARTBEAT_SECONDS),
        "supported_job_types": list(catalog.supported_job_types()),
        "system_job_types": list(catalog.SYSTEM_JOB_TYPES),
    }


def worker_heartbeat(db: Session, worker_id: str, payload: Any) -> dict[str, Any]:
    """Ghi nhận heartbeat + trả trạng thái enabled/lease để worker tự điều chỉnh."""
    _require_tables(db)
    settings = get_settings()
    row = _worker_row(db, worker_id)
    if row is None:
        raise RemoteWorkerError(
            "Worker chưa đăng ký. Gọi /register trước.",
            status_code=409,
            code="not_registered",
        )
    current_job_id = getattr(payload, "current_job_id", None)
    result = sync_workers.worker_heartbeat(
        db,
        worker_id=worker_id,
        status=getattr(payload, "status", None) or "IDLE",
        current_job_id=(current_job_id if current_job_id is not None else "keep"),
        resources=_as_dict(getattr(payload, "resources", None)),
        outbox=_as_dict(getattr(payload, "outbox", None)),
        last_error=getattr(payload, "last_error", None),
    )
    return {
        "ok": True,
        "enabled": bool((result or {}).get("enabled", True)),
        "server_time": iso_utc(utcnow()),
        "lease_seconds": int(settings.SYNC_WORKER_LEASE_SECONDS),
        "heartbeat_interval_seconds": int(settings.SYNC_WORKER_HEARTBEAT_SECONDS),
    }


def claim_job(db: Session, worker_id: str, payload: Any) -> dict[str, Any]:
    """Worker nhận 1 job theo capability — claim nguyên tử, không trùng job."""
    _require_tables(db)
    row = _worker_row(db, worker_id)
    if row is None:
        raise RemoteWorkerError(
            "Worker chưa đăng ký. Gọi /register trước.",
            status_code=409,
            code="not_registered",
        )
    if not to_int(row.get("enabled"), 1):
        return {"ok": True, "job": None, "disabled": True}

    requested = [
        str(item).strip()
        for item in (getattr(payload, "capabilities", None) or [])
        if str(item).strip()
    ]
    stored = capabilities_from_row(row)
    # Chỉ nhận loại dữ liệu mà CẢ worker khai báo và server đã cấp phép (nếu có).
    if requested and stored:
        capabilities = [item for item in requested if item in stored]
    else:
        capabilities = requested or stored

    claimed = sync_jobs.claim_job(
        db,
        worker_id=worker_id,
        lease_seconds=int(getattr(payload, "lease_seconds", 0) or 0) or None,
        max_concurrent=int(getattr(payload, "max_concurrent", 0) or 0) or None,
        capabilities=capabilities or None,
    )
    if claimed is None:
        return {"ok": True, "job": None}
    job = sync_jobs.get_job_detail(db, int(claimed["job_id"]))
    return {
        "ok": True,
        "job": {
            "job_id": int(claimed["job_id"]),
            "lease_token": claimed["lease_token"],
            "lease_seconds": int(claimed["lease_seconds"]),
            "job_type": job["job_type"],
            "job_label": job["job_label"],
            "source_code": job["source_code"],
            "scope_type": job["scope_type"],
            "scope_value": job.get("scope_value"),
            "params": job.get("params") or {},
            "items": [
                {"item_key": item["item_key"], "symbol": item["symbol"]}
                for item in sync_jobs.list_job_items(
                    db, int(claimed["job_id"]), status="PENDING", page_size=1000
                )["items"]
            ],
        },
    }


def _job_state(db: Session, job_id: int) -> dict[str, Any] | None:
    row = db.execute(
        text(
            "SELECT id, job_type, status, worker_id, lease_token, lease_expires_at, "
            "cancel_requested, total_items FROM sync_jobs WHERE id = :id"
        ),
        {"id": int(job_id)},
    ).mappings().first()
    return dict(row) if row else None


def _require_lease(db: Session, job_id: int, worker_id: str, lease_token: str) -> dict[str, Any]:
    """Kiểm tra lease (fencing) — trả state hoặc ném 409/404 tương ứng."""
    state = _job_state(db, job_id)
    if state is None:
        raise RemoteWorkerError("Job không tồn tại.", status_code=404, code="job_not_found")
    if str(state["status"]) not in (
        catalog.STATUS_RUNNING,
        catalog.STATUS_CANCEL_REQUESTED,
    ):
        raise RemoteWorkerError(
            f"Job đã kết thúc ({state['status']}).",
            status_code=409,
            code="job_finished",
        )
    if str(state.get("worker_id") or "") != worker_id:
        raise RemoteWorkerError(
            "Job không thuộc worker này (đã được worker khác nhận).",
            status_code=409,
            code="stale_lease",
        )
    if str(state.get("lease_token") or "") != str(lease_token):
        raise RemoteWorkerError(
            "lease_token không khớp — kết quả thuộc lease cũ.",
            status_code=409,
            code="stale_lease",
        )
    return state


def renew_lease(db: Session, worker_id: str, job_id: int, payload: Any) -> dict[str, Any]:
    """Gia hạn lease khi job chạy lâu; trả cờ hủy để worker dừng an toàn."""
    _require_tables(db)
    token = str(getattr(payload, "lease_token", "") or "")
    state = _job_state(db, job_id)
    if state is None:
        raise RemoteWorkerError("Job không tồn tại.", status_code=404, code="job_not_found")
    if str(state["status"]) not in (
        catalog.STATUS_RUNNING,
        catalog.STATUS_CANCEL_REQUESTED,
    ):
        return {"ok": True, "active": False, "status": state["status"], "code": "job_finished"}
    _require_lease(db, job_id, worker_id, token)
    heartbeat = sync_jobs.heartbeat_job(
        db,
        job_id=int(job_id),
        worker_id=worker_id,
        lease_token=token,
        lease_seconds=int(getattr(payload, "lease_seconds", 0) or 0) or None,
    )
    if heartbeat is None:
        raise RemoteWorkerError(
            "Lease đã mất (worker khác đã nhận job).",
            status_code=409,
            code="stale_lease",
        )
    return {
        "ok": True,
        "active": True,
        "status": heartbeat.get("status"),
        "cancel_requested": bool(heartbeat.get("cancel_requested")),
        "lease_expires_at": heartbeat.get("lease_expires_at"),
        "lease_seconds": int(heartbeat.get("lease_seconds") or 0),
    }


def report_progress(db: Session, worker_id: str, job_id: int, payload: Any) -> dict[str, Any]:
    """Ghi tiến độ + checkpoint; trả ``cancel_requested`` cho worker."""
    _require_tables(db)
    token = str(getattr(payload, "lease_token", "") or "")
    state = _require_lease(db, job_id, worker_id, token)
    current = int(getattr(payload, "current", 0) or 0)
    total = int(getattr(payload, "total", 0) or 0)
    message = getattr(payload, "message", None) or getattr(payload, "stage", None)
    checkpoint = getattr(payload, "checkpoint", None)
    ok = sync_jobs.set_job_progress(
        db,
        job_id=int(job_id),
        worker_id=worker_id,
        lease_token=token,
        message=message,
        checkpoint=checkpoint if isinstance(checkpoint, dict) else None,
    )
    if not ok:
        raise RemoteWorkerError(
            "Lease đã mất (worker khác đã nhận job).",
            status_code=409,
            code="stale_lease",
        )
    if total > 0:
        percent = round(min(100.0, max(0.0, current * 100.0 / total)), 2)
        db.execute(
            text(
                "UPDATE sync_jobs SET progress_percent = :percent, updated_at = :now "
                "WHERE id = :id AND lease_token = :token"
            ),
            {"percent": percent, "now": utcnow(), "id": int(job_id), "token": token},
        )
        db.commit()
    for item in getattr(payload, "items", None) or []:
        db.execute(
            text(
                "UPDATE sync_job_items SET message = :message, last_heartbeat_at = :now, "
                "updated_at = :now WHERE job_id = :job_id AND item_key = :key "
                "AND status = 'PENDING'"
            ),
            {
                "message": (getattr(item, "message", None) or None)
                and str(getattr(item, "message", None))[:255],
                "now": utcnow(),
                "job_id": int(job_id),
                "key": str(getattr(item, "item_key", ""))[:64],
            },
        )
    db.commit()
    return {
        "ok": True,
        "job_id": int(job_id),
        "cancel_requested": bool(to_int(state.get("cancel_requested"))),
        "status": state["status"],
    }


#: Trạng thái worker báo → trạng thái kết thúc của job engine.
_RESULT_STATUS_MAP = {
    "success": catalog.STATUS_SUCCESS,
    "partial": catalog.STATUS_PARTIAL_SUCCESS,
    "failed": catalog.STATUS_FAILED,
    "cancelled": catalog.STATUS_CANCELLED,
}


def submit_result(db: Session, worker_id: str, job_id: int, payload: Any) -> dict[str, Any]:
    """Nhận kết quả job từ worker — **idempotent**, fencing theo ``lease_token``.

    - Job đã kết thúc bởi **chính** worker này ⇒ trả ``already_reported`` (không ghi lại).
    - Job đã được worker khác nhận ⇒ 409 ``stale_lease`` (không ghi đè kết quả cũ).
    - Đơn vị đã có kết quả cuối ⇒ bỏ qua (không nhân bản, không ghi trùng).
    """
    _require_tables(db)
    token = str(getattr(payload, "lease_token", "") or "")
    state = _job_state(db, job_id)
    if state is None:
        raise RemoteWorkerError("Job không tồn tại.", status_code=404, code="job_not_found")

    current_status = str(state["status"])
    owner = str(state.get("worker_id") or "")
    if current_status in catalog.TERMINAL_STATUSES:
        if owner == worker_id:
            return {
                "ok": True,
                "job_id": int(job_id),
                "status": current_status,
                "already_reported": True,
                "processed_items": 0,
                "remaining_items": 0,
            }
        raise RemoteWorkerError(
            "Job đã được worker khác báo cáo kết quả.",
            status_code=409,
            code="stale_lease",
        )
    _require_lease(db, job_id, worker_id, token)

    applied = 0
    already = 0
    missing: list[str] = []
    for item in getattr(payload, "items", None) or []:
        key = str(getattr(item, "item_key", "") or "")[:64]
        if not key:
            continue
        row = db.execute(
            text(
                "SELECT id, status FROM sync_job_items WHERE job_id = :job_id "
                "AND item_key = :key LIMIT 1"
            ),
            {"job_id": int(job_id), "key": key},
        ).mappings().first()
        if row is None:
            missing.append(key)
            continue
        if str(row["status"]) != catalog.ITEM_PENDING:
            # Đã có kết quả cuối (worker gửi lặp do retry mạng) ⇒ idempotent.
            already += 1
            continue
        recorded = sync_jobs.record_item_result(
            db,
            job_id=int(job_id),
            item_id=int(row["id"]),
            status=str(getattr(item, "status", "") or catalog.ITEM_FAILED).upper()[:16],
            records_updated=int(getattr(item, "records_updated", 0) or 0),
            source_code=getattr(item, "source_code", None),
            message=getattr(item, "message", None),
            error_detail=getattr(item, "error_detail", None),
            attempts=int(getattr(item, "attempts", 1) or 1),
            lease_token=token,
        )
        if recorded is False:
            raise RemoteWorkerError(
                "Lease đã mất trong lúc ghi kết quả.",
                status_code=409,
                code="stale_lease",
            )
        applied += 1

    remaining = int(
        db.execute(
            text(
                "SELECT COUNT(*) FROM sync_job_items WHERE job_id = :job_id "
                "AND status = 'PENDING'"
            ),
            {"job_id": int(job_id)},
        ).scalar()
        or 0
    )
    reported_status = str(getattr(payload, "status", "success") or "success").lower()
    final_status = _RESULT_STATUS_MAP.get(reported_status, catalog.STATUS_SUCCESS)

    # Hủy: đóng các đơn vị còn lại rồi chốt CANCELLED ngay.
    if final_status == catalog.STATUS_CANCELLED:
        db.execute(
            text(
                "UPDATE sync_job_items SET status = 'CANCELLED', "
                "message = 'Đã hủy theo yêu cầu quản trị viên', updated_at = :now "
                "WHERE job_id = :job_id AND status = 'PENDING'"
            ),
            {"now": utcnow(), "job_id": int(job_id)},
        )
        db.commit()
        remaining = 0

    result: dict[str, Any] = {
        "ok": True,
        "job_id": int(job_id),
        "already_reported": False,
        "applied_items": applied,
        "already_reported_items": already,
        "remaining_items": remaining,
        "missing_items": missing[:20],
    }
    if remaining > 0:
        result["status"] = current_status
        result["pending_finish"] = True
        return result

    finished = sync_jobs.finish_job(
        db,
        job_id=int(job_id),
        status=final_status,
        error_message=getattr(payload, "message", None),
        lease_token=token,
    )
    if finished is None:
        raise RemoteWorkerError(
            "Lease đã mất khi chốt job.", status_code=409, code="stale_lease"
        )
    sync_workers.increment_worker_counters(
        db,
        worker_id,
        success=final_status in (catalog.STATUS_SUCCESS, catalog.STATUS_PARTIAL_SUCCESS),
    )
    result["status"] = finished["status"]
    result["pending_finish"] = False
    result["records_updated"] = int(finished.get("records_updated") or 0)
    # Cập nhật trạng thái worker + tài nguyên lần cuối (nếu gửi kèm).
    sync_workers.worker_heartbeat(
        db,
        worker_id=worker_id,
        status="IDLE",
        current_job_id=None,
        resources=_as_dict(getattr(payload, "resources", None)),
        outbox=_as_dict(getattr(payload, "outbox", None)),
    )
    return result


__all__ = [
    "RemoteWorkerError",
    "capabilities_from_row",
    "claim_job",
    "register_worker",
    "renew_lease",
    "report_progress",
    "submit_result",
    "worker_heartbeat",
]


