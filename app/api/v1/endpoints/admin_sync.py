"""API quản trị Trung tâm đồng bộ dữ liệu (ADMIN05B / TASK 03).

- **Mọi endpoint** dùng ``Depends(require_admin)`` (anonymous 401, user 403).
- **Chỉ đọc** trừ các thao tác được audit cùng transaction: chạy ngay, sửa lịch,
  hủy job, retry job (audit lỗi ⇒ 503, rollback).
- **Không trả credential/secret/lease_token**; không có endpoint shell/SQL tùy ý.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.rate_limit import get_client_ip
from app.core.security import require_admin
from app.db.database import get_db
from app.models.models import User
from app.services import admin_sync
from app.services.admin_common import AdminActionError, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE

router = APIRouter()


class SyncTaskScheduleUpdateRequest(BaseModel):
    """Cập nhật lịch 1 tác vụ — trường bỏ trống giữ nguyên; ``null`` để xóa khung giờ."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    interval_minutes: int | None = Field(default=None, ge=0, le=10080)
    priority: int | None = Field(default=None, ge=1, le=1000)
    window_start: str | None = Field(default=None, max_length=5)
    window_end: str | None = Field(default=None, max_length=5)
    business_days_only: bool | None = None
    symbol_limit: int | None = Field(default=None, ge=1, le=2000)
    batch_size: int | None = Field(default=None, ge=1, le=5000)


class SyncRunRequest(BaseModel):
    """Yêu cầu đồng bộ ngay: tất cả mã hoặc danh sách mã cụ thể."""

    model_config = ConfigDict(extra="forbid")

    job_type: Literal[
        "news", "prices", "company_profile", "events", "financial_indicators"
    ]
    scope: Literal["all", "symbols"] = "all"
    symbols: list[str] = Field(default_factory=list, max_length=2000)


def _http_error(exc: AdminActionError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/api/admin/sync/overview")
def admin_sync_overview(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Tổng quan API server + Collector + tác vụ + hàng đợi (chỉ đọc)."""
    return admin_sync.get_sync_overview(db)


@router.get("/api/admin/sync/collectors")
def admin_sync_collectors(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách collector + online/offline + tài nguyên từ heartbeat thật."""
    return admin_sync.get_sync_collectors(db)


@router.get("/api/admin/sync/collectors/{collector_id}/heartbeats")
def admin_sync_collector_heartbeats(
    collector_id: str,
    limit: int = Query(60, ge=5, le=360),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Chuỗi heartbeat gần nhất cho biểu đồ RAM/CPU (dữ liệu thật)."""
    return admin_sync.get_heartbeat_series(db, collector_id, limit=limit)


@router.get("/api/admin/sync/tasks")
def admin_sync_tasks(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách tác vụ được phép, lịch hiện hành và nguồn chưa hỗ trợ."""
    return admin_sync.get_sync_tasks(db)


@router.patch("/api/admin/sync/tasks/{task_name}/schedule")
def admin_sync_task_schedule(
    task_name: str,
    payload: SyncTaskScheduleUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Bật/tắt + cấu hình lịch từng tác vụ (audit cùng transaction)."""
    try:
        return admin_sync.update_task_schedule(
            db,
            admin=admin,
            task_name=task_name,
            payload=payload.model_dump(exclude_unset=True),
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/sync/run")
def admin_sync_run(
    payload: SyncRunRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Tạo yêu cầu đồng bộ ngay (tất cả mã hoặc mã cụ thể)."""
    try:
        return admin_sync.trigger_sync(
            db,
            admin=admin,
            job_type=payload.job_type,
            scope=payload.scope,
            symbols=payload.symbols,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)

@router.get("/api/admin/sync/jobs")
def admin_sync_jobs(
    job_type: str | None = Query(None, max_length=32),
    status: str = Query("all", max_length=24),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Lịch sử job đồng bộ (phân trang backend)."""
    try:
        return admin_sync.list_sync_jobs(
            db,
            job_type=None if job_type in (None, "", "all") else job_type,
            status=status,
            page=page,
            page_size=page_size,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/sync/jobs/{job_id}")
def admin_sync_job_detail(
    job_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Chi tiết job: tiến độ, payload, kết quả, lỗi (không có lease_token)."""
    try:
        return admin_sync.get_sync_job_detail(db, job_id)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/sync/jobs/{job_id}/cancel")
def admin_sync_job_cancel(
    job_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Hủy job an toàn (queued ⇒ cancelled; leased ⇒ đặt cờ dừng)."""
    try:
        return admin_sync.cancel_sync_job(
            db, admin=admin, job_id=job_id, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/sync/jobs/{job_id}/retry")
def admin_sync_job_retry(
    job_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Retry job thất bại/hủy/partial (đưa về hàng đợi)."""
    try:
        return admin_sync.retry_sync_job(
            db, admin=admin, job_id=job_id, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/sync/outbox")
def admin_sync_outbox(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Trạng thái SQLite outbox của collector (từ heartbeat thật)."""
    return admin_sync.get_sync_outbox(db)


@router.get("/api/admin/sync/notify-queue")
def admin_sync_notify_queue(
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Trạng thái hàng đợi Notify bền vững + các dòng gần nhất."""
    return admin_sync.get_sync_notify_queue(db, limit=limit)


@router.get("/api/admin/sync/errors")
def admin_sync_errors(
    limit: int = Query(30, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Nhật ký lỗi gần đây (collector result + sync_logs + heartbeat)."""
    return admin_sync.get_sync_errors(db, limit=limit)


__all__ = ["router"]

