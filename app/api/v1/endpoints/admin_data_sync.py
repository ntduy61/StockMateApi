"""API quản trị Data Sync Management (ADMIN05B.1–05B.9).

Lưu ý route: ``/api/admin/sync/*`` đã được Trung tâm đồng bộ Collector dùng từ
ADMIN05B trước; các endpoint của job engine mới nằm dưới ``/api/admin/data-sync/*``
(điều chỉnh route theo convention hiện có, không phá API cũ). ``/api/admin/data-sources/*``
và ``/api/admin/data-quality/*`` giữ đúng như đề xuất (không trùng endpoint cũ).

Mọi endpoint: ``require_permission`` (admin) + validate Pydantic ``extra=forbid``
+ audit cho mọi thao tác ghi. Không có endpoint nhận shell/SQL/URL tùy ý.
"""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.rate_limit import get_client_ip
from app.db.database import get_db
from app.models.models import User
from app.services import (
    data_sources,
    sync_data_quality,
    sync_hub,
    sync_jobs,
    sync_scheduler,
    sync_workers,
)
from app.services.admin_common import AdminActionError, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.services.admin_permissions import (
    PERM_DATASOURCE_MANAGE,
    PERM_DATASOURCE_TEST,
    PERM_DATASOURCE_VIEW,
    PERM_DATAQUALITY_EXECUTE,
    PERM_DATAQUALITY_VIEW,
    PERM_SYNC_CANCEL,
    PERM_SYNC_EXECUTE,
    PERM_SYNC_RETRY,
    PERM_SYNC_SCHEDULE_MANAGE,
    PERM_SYNC_VIEW,
    PERM_WORKER_MANAGE,
    PERM_WORKER_VIEW,
    require_permission,
)

router = APIRouter()


class SyncScopeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["symbol", "symbols", "exchange", "all"] = "all"
    symbols: list[str] = Field(default_factory=list, max_length=2000)
    exchange: str | None = Field(default=None, max_length=10)


class SyncOptionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    only_new: bool = True
    force_resync: bool = False
    delay_ms: int | None = Field(default=None, ge=0, le=10_000)
    retries: int | None = Field(default=None, ge=0, le=5)
    timeout_seconds: int | None = Field(default=None, ge=30, le=21_600)
    priority: int | None = Field(default=None, ge=1, le=1000)
    pages: int | None = Field(default=None, ge=1, le=5)
    page_size: int | None = Field(default=None, ge=1, le=50)
    from_date: str | None = Field(default=None, max_length=10)
    to_date: str | None = Field(default=None, max_length=10)


class SyncJobCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_type: str = Field(..., min_length=1, max_length=40)
    source_code: str | None = Field(default=None, max_length=40)
    scope: SyncScopeRequest = Field(default_factory=SyncScopeRequest)
    options: SyncOptionsRequest = Field(default_factory=SyncOptionsRequest)
    confirm_all: bool = False


class SyncScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=100)
    job_type: str = Field(..., min_length=1, max_length=40)
    source_code: str | None = Field(default=None, max_length=40)
    scope: SyncScopeRequest = Field(default_factory=SyncScopeRequest)
    options: SyncOptionsRequest = Field(default_factory=SyncOptionsRequest)
    cron_expression: str = Field(..., min_length=5, max_length=64)
    timezone: str | None = Field(default=None, max_length=64)
    enabled: bool = True


class DataSourceUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout_seconds: int | None = Field(default=None, ge=1, le=120)
    retry_count: int | None = Field(default=None, ge=0, le=5)
    delay_ms: int | None = Field(default=None, ge=0, le=10_000)
    rate_limit_per_minute: int | None = Field(default=None, ge=1, le=600)
    priority: int | None = Field(default=None, ge=1, le=1000)
    notes: str | None = Field(default=None, max_length=255)


class DataSourcePriorityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capability: str = Field(..., min_length=1, max_length=40)
    source_code: str = Field(..., min_length=1, max_length=40)
    priority: int = Field(..., ge=1, le=1000)
    is_fallback: bool = False
    enabled: bool = True


class DataQualityResyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_ids: list[int] = Field(..., min_length=1, max_length=500)
    job_type: str | None = Field(default=None, max_length=40)

def _http_error(exc: AdminActionError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _scope_kwargs(scope: SyncScopeRequest) -> dict[str, Any]:
    return {"symbols": list(scope.symbols), "exchange": scope.exchange}


def _options_dict(options: SyncOptionsRequest) -> dict[str, Any]:
    return options.model_dump(exclude_none=True)


def _range_bounds(date_from: date | None, date_to: date | None) -> tuple[datetime | None, datetime | None]:
    start = datetime.combine(date_from, dt_time.min) if date_from else None
    end = (
        datetime.combine(date_to + timedelta(days=1), dt_time.min) - timedelta(seconds=1)
        if date_to
        else None
    )
    if start and end and start > end:
        raise HTTPException(status_code=422, detail="Khoảng thời gian lọc không hợp lệ.")
    return start, end


# ------------------------------------------------------------------ Dashboard
@router.get("/api/admin/data-sync/dashboard")
def data_sync_dashboard(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_SYNC_VIEW)),
):
    """Tổng quan đồng bộ (số liệu thật từ DB: job, nguồn, worker, độ mới dữ liệu)."""
    try:
        return sync_jobs.get_dashboard(db)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/data-sync/overview")
def data_sync_overview(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_SYNC_VIEW)),
):
    """Trung tâm đồng bộ thống nhất: job engine + hàng đợi Collector cũ + VPS."""
    return sync_hub.get_unified_overview(db)


@router.get("/api/admin/data-sync/job-types")
def data_sync_job_types(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_SYNC_VIEW)),
):
    """17 loại dữ liệu + trạng thái hỗ trợ thật + nguồn khả dụng cho UI."""
    return sync_jobs.get_job_types_catalog(db)


# ----------------------------------------------------------------------- Jobs
@router.get("/api/admin/data-sync/jobs")
def data_sync_list_jobs(
    job_type: str | None = Query(None, max_length=40),
    status: str | None = Query(None, max_length=24),
    source: str | None = Query(None, max_length=40),
    symbol: str | None = Query(None, max_length=20),
    schedule_id: int | None = Query(None, ge=1),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    search: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_SYNC_VIEW)),
):
    """Lịch sử tác vụ đồng bộ (lọc + phân trang server-side)."""
    start, end = _range_bounds(date_from, date_to)
    try:
        return sync_jobs.list_jobs(
            db,
            job_type=job_type,
            status=status,
            source=source,
            symbol=symbol,
            schedule_id=schedule_id,
            date_from=start,
            date_to=end,
            search=search,
            page=page,
            page_size=page_size,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sync/jobs")
def data_sync_create_job(
    payload: SyncJobCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_SYNC_EXECUTE)),
):
    """Tạo tác vụ đồng bộ thủ công (trả về ngay — worker chạy nền)."""
    try:
        return sync_jobs.create_job(
            db,
            job_type=payload.job_type,
            source_code=payload.source_code,
            scope_type=payload.scope.type,
            options=_options_dict(payload.options),
            admin=admin,
            confirm_all=payload.confirm_all,
            ip_address=get_client_ip(request),
            **_scope_kwargs(payload.scope),
        )
    except AdminActionError as exc:
        raise _http_error(exc)

@router.get("/api/admin/data-sync/jobs/{job_id}")
def data_sync_job_detail(
    job_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_SYNC_VIEW)),
):
    try:
        return sync_jobs.get_job_detail(db, job_id)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/data-sync/jobs/{job_id}/items")
def data_sync_job_items(
    job_id: int,
    status: str | None = Query(None, max_length=16),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_SYNC_VIEW)),
):
    try:
        return sync_jobs.list_job_items(db, job_id, status=status, page=page, page_size=page_size)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/data-sync/jobs/{job_id}/logs")
def data_sync_job_logs(
    job_id: int,
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_SYNC_VIEW)),
):
    try:
        return sync_jobs.list_job_logs(db, job_id, limit=limit)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sync/jobs/{job_id}/retry")
def data_sync_job_retry(
    job_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_SYNC_RETRY)),
):
    try:
        return sync_jobs.retry_job(
            db, admin=admin, job_id=job_id, only_failed=False, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sync/jobs/{job_id}/retry-failed")
def data_sync_job_retry_failed(
    job_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_SYNC_RETRY)),
):
    try:
        return sync_jobs.retry_job(
            db, admin=admin, job_id=job_id, only_failed=True, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sync/jobs/{job_id}/cancel")
def data_sync_job_cancel(
    job_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_SYNC_CANCEL)),
):
    try:
        return sync_jobs.cancel_job(
            db, admin=admin, job_id=job_id, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ------------------------------------------------------------------ Schedules
@router.get("/api/admin/data-sync/schedules")
def data_sync_list_schedules(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_SYNC_VIEW)),
):
    try:
        return sync_scheduler.list_schedules(db)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sync/schedules")
def data_sync_create_schedule(
    payload: SyncScheduleRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_SYNC_SCHEDULE_MANAGE)),
):
    body = payload.model_dump(exclude_none=True)
    body["options"] = _options_dict(payload.options)
    body.update(_scope_kwargs(payload.scope))
    body.pop("scope", None)
    try:
        return sync_scheduler.create_schedule(
            db, admin=admin, payload=body, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.put("/api/admin/data-sync/schedules/{schedule_id}")
def data_sync_update_schedule(
    schedule_id: int,
    payload: SyncScheduleRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_SYNC_SCHEDULE_MANAGE)),
):
    body = payload.model_dump(exclude_none=True)
    body["options"] = _options_dict(payload.options)
    body.update(_scope_kwargs(payload.scope))
    body.pop("scope", None)
    try:
        return sync_scheduler.update_schedule(
            db, admin=admin, schedule_id=schedule_id, payload=body, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sync/schedules/{schedule_id}/toggle")
def data_sync_toggle_schedule(
    schedule_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_SYNC_SCHEDULE_MANAGE)),
):
    try:
        return sync_scheduler.toggle_schedule(
            db, admin=admin, schedule_id=schedule_id, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sync/schedules/{schedule_id}/run")
def data_sync_run_schedule(
    schedule_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_SYNC_SCHEDULE_MANAGE)),
):
    try:
        return sync_scheduler.run_schedule_now(
            db, admin=admin, schedule_id=schedule_id, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)

# -------------------------------------------------------------------- Workers
@router.get("/api/admin/data-sync/workers")
def data_sync_list_workers(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_WORKER_VIEW)),
):
    return sync_workers.list_workers(db)


@router.get("/api/admin/data-sync/workers/{worker_ref}")
def data_sync_worker_detail(
    worker_ref: str,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_WORKER_VIEW)),
):
    try:
        return sync_workers.get_worker(db, worker_ref)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sync/workers/{worker_ref}/toggle")
def data_sync_toggle_worker(
    worker_ref: str,
    request: Request,
    enabled: bool | None = Query(None),
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_WORKER_MANAGE)),
):
    try:
        return sync_workers.toggle_worker(
            db,
            admin=admin,
            worker_ref=worker_ref,
            enabled=enabled,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ---------------------------------------------------------------- Data Sources
@router.get("/api/admin/data-sources")
def data_sources_list(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_DATASOURCE_VIEW)),
):
    return data_sources.list_data_sources(db)


@router.get("/api/admin/data-sources/{source_id}")
def data_sources_detail(
    source_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_DATASOURCE_VIEW)),
):
    try:
        return data_sources.get_data_source(db, source_id)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.put("/api/admin/data-sources/{source_id}")
def data_sources_update(
    source_id: int,
    payload: DataSourceUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_DATASOURCE_MANAGE)),
):
    try:
        return data_sources.update_data_source(
            db,
            admin=admin,
            source_id=source_id,
            payload=payload.model_dump(exclude_none=True),
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sources/{source_id}/test")
def data_sources_test(
    source_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_DATASOURCE_TEST)),
):
    try:
        return data_sources.test_data_source(
            db, admin=admin, source_id=source_id, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sources/{source_id}/toggle")
def data_sources_toggle(
    source_id: int,
    request: Request,
    enabled: bool | None = Query(None),
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_DATASOURCE_MANAGE)),
):
    try:
        return data_sources.toggle_data_source(
            db,
            admin=admin,
            source_id=source_id,
            enabled=enabled,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-sources/priorities")
def data_sources_priority(
    payload: DataSourcePriorityRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_DATASOURCE_MANAGE)),
):
    """Thiết lập nguồn ưu tiên / dự phòng cho 1 loại dữ liệu."""
    try:
        return data_sources.set_source_priority(
            db,
            admin=admin,
            capability=payload.capability,
            source_code=payload.source_code,
            priority=payload.priority,
            is_fallback=payload.is_fallback,
            enabled=payload.enabled,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)

# --------------------------------------------------------------- Data Quality
@router.get("/api/admin/data-quality")
def data_quality_list(
    status: str | None = Query("OPEN", max_length=16),
    severity: str | None = Query(None, max_length=16),
    check_code: str | None = Query(None, max_length=40),
    symbol: str | None = Query(None, max_length=20),
    source: str | None = Query(None, max_length=40),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    search: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_permission(PERM_DATAQUALITY_VIEW)),
):
    """Danh sách vấn đề chất lượng dữ liệu + thống kê (lọc/phân trang server-side)."""
    start, end = _range_bounds(date_from, date_to)
    try:
        return sync_data_quality.list_issues(
            db,
            status=status,
            severity=severity,
            check_code=check_code,
            symbol=symbol,
            source=source,
            date_from=start,
            date_to=end,
            search=search,
            page=page,
            page_size=page_size,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-quality/check")
def data_quality_check(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_DATAQUALITY_EXECUTE)),
):
    """Chạy kiểm tra chất lượng dữ liệu (chỉ đọc dữ liệu nghiệp vụ — không tự sửa)."""
    try:
        return sync_data_quality.run_data_quality_check(
            db, admin=admin, ip_address=get_client_ip(request)
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-quality/check-jobs")
def data_quality_check_job(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_DATAQUALITY_EXECUTE)),
):
    """Tạo job nền kiểm tra chất lượng dữ liệu (ADMIN05C — không giữ request).

    Trả về job PENDING; Worker chạy ``data_quality_check`` nội bộ. Endpoint
    ``POST /api/admin/data-quality/check`` (đồng bộ) vẫn giữ để tương thích.
    """
    try:
        return sync_jobs.create_job(
            db,
            job_type="data_quality_check",
            scope_type="all",
            options={},
            admin=admin,
            confirm_all=True,
            require_confirmation=False,
            check_cron=False,
            dedupe=True,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/data-quality/resync")
def data_quality_resync(
    payload: DataQualityResyncRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_permission(PERM_DATAQUALITY_EXECUTE)),
):
    """Tạo job đồng bộ lại từ danh sách vấn đề đã chọn."""
    try:
        return sync_data_quality.resync_from_issues(
            db,
            admin=admin,
            issue_ids=payload.issue_ids,
            job_type_override=payload.job_type,
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


__all__ = ["router"]
