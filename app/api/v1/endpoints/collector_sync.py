"""Endpoint job engine cho Remote Sync Worker (ADMIN05C / TASK 03).

Cùng cơ chế bảo vệ với endpoint Collector hiện có: feature flag
``COLLECTOR_API_ENABLED`` + HMAC-SHA256 + timestamp + nonce + rate limit
(``get_collector_context``). Không mở MariaDB ra Internet; VPS Collector chỉ
cần outbound HTTPS tới API chính.

Luồng: register → heartbeat (định kỳ) → claim → [lease/progress] → result.
"""

from __future__ import annotations

import logging
from typing import Any, Type, TypeVar

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.v1.endpoints.collector import _parse_body, get_collector_context
from app.core.config import get_settings
from app.db.database import get_db
from app.schemas.collector_sync import (
    SyncWorkerClaimRequest,
    SyncWorkerHeartbeatRequest,
    SyncWorkerLeaseRequest,
    SyncWorkerProgressRequest,
    SyncWorkerRegisterRequest,
    SyncWorkerResultRequest,
)
from app.services import sync_remote
from app.services.collector_auth import CollectorContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/collector/sync", tags=["Collector"])

ModelT = TypeVar("ModelT", bound=BaseModel)


def _remote_error(exc: sync_remote.RemoteWorkerError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail={"message": exc.message, "code": exc.code},
    )


def _guard_remote_enabled() -> None:
    settings = get_settings()
    if not settings.SYNC_REMOTE_WORKER_ENABLED:
        raise HTTPException(status_code=404, detail="Not Found")


def _parse_optional(ctx: CollectorContext, model: Type[ModelT]) -> ModelT:
    """Body có thể rỗng (vd. claim không kèm capability) ⇒ dùng mặc định."""
    if not ctx.body:
        return model()
    return _parse_body(ctx, model)


@router.post("/register")
async def worker_register(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Đăng ký worker (worker_id = collector_id đã xác thực HMAC)."""
    _guard_remote_enabled()
    payload = _parse_body(ctx, SyncWorkerRegisterRequest)
    try:
        return sync_remote.register_worker(db, ctx.collector_id, payload)
    except sync_remote.RemoteWorkerError as exc:
        raise _remote_error(exc)


@router.post("/heartbeat")
async def worker_heartbeat(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Heartbeat + tài nguyên CPU/RAM/disk + trạng thái outbox."""
    _guard_remote_enabled()
    payload = _parse_optional(ctx, SyncWorkerHeartbeatRequest)
    try:
        return sync_remote.worker_heartbeat(db, ctx.collector_id, payload)
    except sync_remote.RemoteWorkerError as exc:
        raise _remote_error(exc)


@router.post("/jobs/claim")
async def worker_claim(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Nhận 1 job theo capability (lease token + danh sách đơn vị)."""
    _guard_remote_enabled()
    payload = _parse_optional(ctx, SyncWorkerClaimRequest)
    try:
        return sync_remote.claim_job(db, ctx.collector_id, payload)
    except sync_remote.RemoteWorkerError as exc:
        raise _remote_error(exc)


@router.post("/jobs/{job_id}/lease")
async def worker_renew_lease(
    job_id: int,
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Gia hạn lease (renew) + nhận cờ hủy của Admin."""
    _guard_remote_enabled()
    payload = _parse_body(ctx, SyncWorkerLeaseRequest)
    try:
        return sync_remote.renew_lease(db, ctx.collector_id, job_id, payload)
    except sync_remote.RemoteWorkerError as exc:
        raise _remote_error(exc)


@router.post("/jobs/{job_id}/progress")
async def worker_progress(
    job_id: int,
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Báo tiến độ + checkpoint; phản hồi ``cancel_requested``."""
    _guard_remote_enabled()
    payload = _parse_body(ctx, SyncWorkerProgressRequest)
    try:
        return sync_remote.report_progress(db, ctx.collector_id, job_id, payload)
    except sync_remote.RemoteWorkerError as exc:
        raise _remote_error(exc)


@router.post("/jobs/{job_id}/result")
async def worker_result(
    job_id: int,
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Gửi kết quả job (idempotent, fencing theo lease token)."""
    _guard_remote_enabled()
    payload = _parse_body(ctx, SyncWorkerResultRequest)
    try:
        return sync_remote.submit_result(db, ctx.collector_id, job_id, payload)
    except sync_remote.RemoteWorkerError as exc:
        raise _remote_error(exc)


__all__ = ["router"]
