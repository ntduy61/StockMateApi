"""Endpoint dành riêng cho StockMateCollector (ADMIN05A / TASK 02).

Tất cả endpoint nằm sau feature flag ``COLLECTOR_API_ENABLED`` (mặc định TẮT):

- ``POST /api/collector/heartbeat`` — nhịp sống + thống kê hàng đợi local.
- ``GET  /api/collector/config`` — cấu hình nguồn/giới hạn (không chứa secret).
- ``POST /api/collector/jobs/claim`` — nhận 1 job đồng bộ có lease.
- ``POST /api/collector/jobs/{job_id}/result`` — báo cáo kết quả đồng bộ.
- ``POST /api/collector/news`` — gửi batch tin tức đã chuẩn hoá.
- ``POST /api/collector/prices`` — gửi batch giá cổ phiếu realtime.

Xác thực: HMAC-SHA256 theo collector id (xem ``app.services.collector_auth``) —
**không** dùng JWT admin. Body được đọc thô để kiểm tra chữ ký + giới hạn kích
thước + validate bằng Pydantic (``extra="forbid"``). Không endpoint nào nhận
câu lệnh SQL/shell.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Type, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.rate_limit import get_client_ip
from app.db.database import get_db
from app.schemas.collector import (
    CompanyProfileBatchRequest,
    FinancialIndicatorBatchRequest,
    HeartbeatRequest,
    JobClaimRequest,
    JobProgressRequest,
    JobResultRequest,
    NewsBatchRequest,
    PriceBatchRequest,
    StockEventBatchRequest,
)
from app.services import collector_service as service
from app.services.collector_auth import (
    CollectorContext,
    authenticate_collector,
    touch_credential,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/collector", tags=["Collector"])

ModelT = TypeVar("ModelT", bound=BaseModel)


async def get_collector_context(
    request: Request,
    db: Session = Depends(get_db),
) -> CollectorContext:
    """Dependency xác thực request collector (flag + size + chữ ký + nonce)."""
    settings = get_settings()
    if not settings.COLLECTOR_API_ENABLED:
        # Mặc định TẮT ⇒ trả 404 để không lộ sự tồn tại của endpoint.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    if request.url.query:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Endpoint collector không nhận query string",
        )
    content_length = (request.headers.get("content-length") or "").strip()
    if content_length.isdigit() and int(content_length) > settings.COLLECTOR_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Payload vượt quá giới hạn cho phép",
        )
    body = await request.body()
    if len(body) > settings.COLLECTOR_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail="Payload vượt quá giới hạn cho phép",
        )
    context = authenticate_collector(
        db,
        method=request.method,
        path=request.url.path,
        headers=request.headers,
        body=body,
    )
    touch_credential(db, context.collector_id, get_client_ip(request))
    return context


def _parse_body(ctx: CollectorContext, model: Type[ModelT]) -> ModelT:
    """Parse JSON thô (đã xác thực chữ ký) + validate schema chặt."""
    if not ctx.body:
        raise HTTPException(
            status_code=422,
            detail="Body JSON là bắt buộc",
        )
    try:
        data: Any = json.loads(ctx.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(
            status_code=422,
            detail="Body không phải JSON hợp lệ",
        )
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=422,
            detail="Body phải là JSON object",
        )
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        details = [
            {
                "loc": list(error.get("loc", [])),
                "msg": str(error.get("msg", ""))[:200],
                "type": error.get("type"),
            }
            for error in exc.errors()[:20]
        ]
        raise HTTPException(
            status_code=422,
            detail={"message": "Dữ liệu không hợp lệ", "errors": details},
        )


def _service_error(exc: service.CollectorServiceError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.post("/heartbeat")
async def collector_heartbeat(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Ghi nhận heartbeat + thống kê hàng đợi local của collector."""
    payload = _parse_body(ctx, HeartbeatRequest)
    return service.record_heartbeat(db, ctx, payload)


@router.get("/config")
async def collector_config(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Cấu hình collector cần (nguồn, giới hạn) — không có secret."""
    return service.build_collector_config(db)


@router.post("/jobs/claim")
async def collector_claim_job(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Nhận 1 công việc đồng bộ có lease (chống chạy trùng)."""
    payload = _parse_body(ctx, JobClaimRequest)
    job = service.claim_job(
        db,
        ctx.collector_id,
        payload.job_types,
        lease_seconds=payload.lease_seconds,
    )
    return {"job": job}


@router.post("/jobs/{job_id}/progress")
async def collector_job_progress(
    job_id: int,
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Báo tiến độ thực của job + nhận cờ hủy an toàn từ Admin."""
    payload = _parse_body(ctx, JobProgressRequest)
    try:
        return service.update_job_progress(db, ctx.collector_id, job_id, payload)
    except service.CollectorServiceError as exc:
        raise _service_error(exc)


@router.post("/jobs/{job_id}/result")
async def collector_job_result(
    job_id: int,
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Báo cáo kết quả đồng bộ cho job đã lease."""
    payload = _parse_body(ctx, JobResultRequest)
    try:
        return service.complete_job(db, ctx.collector_id, job_id, payload)
    except service.CollectorServiceError as exc:
        raise _service_error(exc)


@router.post("/news")
async def collector_news(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Nhận batch tin tức đã chuẩn hoá (idempotent theo URL nguồn)."""
    payload = _parse_body(ctx, NewsBatchRequest)
    try:
        return service.ingest_news_batch(db, ctx, payload)
    except service.CollectorServiceError as exc:
        raise _service_error(exc)


@router.post("/prices")
async def collector_prices(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Nhận batch giá cổ phiếu realtime."""
    payload = _parse_body(ctx, PriceBatchRequest)
    try:
        return service.ingest_prices_batch(db, ctx, payload)
    except service.CollectorServiceError as exc:
        raise _service_error(exc)


@router.post("/company-profiles")
async def collector_company_profiles(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Nhận hồ sơ doanh nghiệp (CafeF CompanyIntro) — cập nhật website/logo/mô tả."""
    payload = _parse_body(ctx, CompanyProfileBatchRequest)
    try:
        return service.ingest_company_profiles_batch(db, ctx, payload)
    except service.CollectorServiceError as exc:
        raise _service_error(exc)


@router.post("/events")
async def collector_events(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Nhận lịch sự kiện doanh nghiệp (CafeF LichSuKien)."""
    payload = _parse_body(ctx, StockEventBatchRequest)
    try:
        return service.ingest_events_batch(db, ctx, payload)
    except service.CollectorServiceError as exc:
        raise _service_error(exc)


@router.post("/financial-indicators")
async def collector_financial_indicators(
    ctx: CollectorContext = Depends(get_collector_context),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Nhận chỉ số tài chính theo kỳ (CafeF FinancialIndicators)."""
    payload = _parse_body(ctx, FinancialIndicatorBatchRequest)
    try:
        return service.ingest_financial_indicators_batch(db, ctx, payload)
    except service.CollectorServiceError as exc:
        raise _service_error(exc)


__all__ = ["router"]