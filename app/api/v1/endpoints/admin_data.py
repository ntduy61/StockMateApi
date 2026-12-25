"""API quản trị dữ liệu: cổ phiếu, thị trường, báo cáo tài chính, chất lượng dữ liệu
(ADMIN03 / TASK 01–04).

- **Mọi endpoint** dùng ``Depends(require_admin)`` ⇒ kiểm tra quyền tại backend
  (anonymous 401, user thường 403).
- **Cổ phiếu**: sửa thông tin cơ bản + bật/tắt trạng thái (mềm) — **không có
  endpoint xóa cứng**; mọi thay đổi ghi audit cùng transaction (audit lỗi ⇒ 503).
- **Thị trường / tài chính / chất lượng dữ liệu**: **chỉ đọc** — không ghi đè giá,
  không tự sửa dữ liệu tài chính.
- Phân trang + giới hạn khoảng ngày ở backend (phù hợp VPS 2GB).
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.rate_limit import get_client_ip
from app.core.security import require_admin
from app.db.database import get_db
from app.models.models import User
from app.services.admin_catalog import (
    get_admin_stock_detail,
    get_admin_stock_facets,
    list_admin_stocks,
    set_admin_stock_active,
    update_admin_stock,
)
from app.services.admin_common import AdminActionError, MAX_PAGE_SIZE
from app.services.admin_financials import (
    get_admin_financials_detail,
    get_admin_financials_overview,
)
from app.services.admin_market import (
    SYMBOL_SEARCH_LIMIT,
    get_admin_market_history,
    get_admin_market_overview,
    list_admin_market_symbols,
)
from app.services.admin_quality import (
    ISSUE_VALUES,
    get_admin_data_quality_summary,
    list_admin_data_quality_stocks,
)
from app.services.admin_users import DEFAULT_PAGE_SIZE

router = APIRouter()

#: Giới hạn cỡ trang cho lịch sử giá ở API quản trị.
MARKET_PAGE_SIZE_MAX = 200


class AdminStockUpdateRequest(BaseModel):
    """Thông tin cơ bản được phép sửa của mã cổ phiếu (trường khác bị bỏ qua)."""

    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, max_length=255)
    industry: str | None = Field(default=None, max_length=150)
    company_type: str | None = Field(default=None, max_length=50)
    listed_date: date | None = None
    website: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=2000)


class AdminStockStatusRequest(BaseModel):
    """Kích hoạt (``active=true``) hoặc vô hiệu hóa (``active=false``) — mềm."""

    active: bool


def _http_error(exc: AdminActionError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


# ------------------------------------------------------------- Cổ phiếu (TASK 01)
@router.get("/api/admin/stocks")
def admin_list_stocks(
    search: str | None = Query(None, max_length=100, description="Mã CK / tên / ngành"),
    exchange: Literal["all", "HOSE", "HNX", "UPCOM"] = "all",
    industry: str | None = Query(None, max_length=150),
    status: Literal["all", "active", "inactive"] = "all",
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    sort_by: Literal[
        "symbol", "name", "exchange", "industry", "status", "updated_at", "id"
    ] = "symbol",
    sort_order: Literal["asc", "desc"] = "asc",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách mã cổ phiếu từ bảng ``stocks`` — tìm kiếm/lọc/phân trang backend."""
    try:
        return list_admin_stocks(
            db,
            search=search,
            exchange=exchange,
            industry=industry,
            status=status,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/stocks/facets")
def admin_stock_facets(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Giá trị bộ lọc thật từ DB (sàn, ngành, trạng thái)."""
    return get_admin_stock_facets(db)


@router.get("/api/admin/stocks/{stock_id}")
def admin_stock_detail(
    stock_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Chi tiết doanh nghiệp + độ phủ dữ liệu (giá, báo cáo, định giá, chỉ tiêu)."""
    try:
        return get_admin_stock_detail(db, stock_id)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.patch("/api/admin/stocks/{stock_id}")
def admin_update_stock(
    stock_id: int,
    data: AdminStockUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Sửa thông tin cơ bản (tên, ngành, loại hình, ngày niêm yết, website, mô tả)."""
    try:
        return update_admin_stock(
            db,
            admin=admin,
            stock_id=stock_id,
            fields=data.model_dump(exclude_unset=True),
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/stocks/{stock_id}/status")
def admin_set_stock_status(
    stock_id: int,
    data: AdminStockStatusRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Kích hoạt / vô hiệu hóa mã cổ phiếu (mềm — không xóa dữ liệu liên quan)."""
    try:
        return set_admin_stock_active(
            db,
            admin=admin,
            stock_id=stock_id,
            active=bool(data.active),
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ------------------------------------------------- Dữ liệu thị trường (TASK 02)
@router.get("/api/admin/market-data/overview")
def admin_market_overview(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Tổng quan dữ liệu giá (chỉ đọc): số bản ghi, ngày giao dịch gần nhất, bất thường."""
    return get_admin_market_overview(db)


@router.get("/api/admin/market-data/symbols")
def admin_market_symbols(
    search: str | None = Query(None, max_length=100),
    limit: int = Query(SYMBOL_SEARCH_LIMIT, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách mã cổ phiếu cho bộ chọn (nhẹ — chỉ bảng ``stocks``)."""
    return list_admin_market_symbols(db, search=search, limit=limit)


@router.get("/api/admin/market-data/{symbol}/history")
def admin_market_history(
    symbol: str,
    from_date: date | None = Query(None, description="Từ ngày (YYYY-MM-DD)"),
    to_date: date | None = Query(None, description="Đến ngày (YYYY-MM-DD)"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=MARKET_PAGE_SIZE_MAX),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Lịch sử OHLCV theo mã + khoảng ngày (chỉ đọc): biểu đồ, thống kê, kiểm tra."""
    try:
        return get_admin_market_history(
            db,
            symbol,
            from_date=from_date,
            to_date=to_date,
            page=page,
            page_size=page_size,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ----------------------------------------------- Báo cáo tài chính (TASK 03)
@router.get("/api/admin/financials/overview")
def admin_financials_overview(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Tổng quan 4 bảng báo cáo tài chính + thời điểm cập nhật gần nhất (chỉ đọc)."""
    return get_admin_financials_overview(db)


@router.get("/api/admin/financials/{symbol}")
def admin_financials_detail(
    symbol: str,
    period_type: Literal["all", "quarter", "year"] = "all",
    year: int | None = Query(None, ge=1990, le=2100),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Báo cáo tài chính theo quý/năm của 1 mã (chỉ đọc) + kiểm tra dữ liệu thiếu."""
    try:
        return get_admin_financials_detail(
            db, symbol, period_type=period_type, year=year
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ---------------------------------------------- Chất lượng dữ liệu (TASK 04)
@router.get("/api/admin/data-quality/summary")
def admin_data_quality_summary(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Thống kê chất lượng dữ liệu toàn hệ thống (chỉ đọc, không tự đồng bộ)."""
    return get_admin_data_quality_summary(db)


@router.get("/api/admin/data-quality/stocks")
def admin_data_quality_stocks(
    issue: Literal[
        "all",
        "ok",
        "needs_sync",
        "no_prices",
        "stale_prices",
        "invalid_prices",
        "no_financials",
        "stale_financials",
        "no_metrics",
        "no_valuations",
        "invalid_values",
    ] = Query("all", description="Lọc theo vấn đề chất lượng dữ liệu"),
    exchange: Literal["all", "HOSE", "HNX", "UPCOM"] = "all",
    status: Literal["all", "active", "inactive"] = "all",
    search: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách mã theo chất lượng dữ liệu để xác định mã cần đồng bộ lại."""
    available = set(ISSUE_VALUES)
    if issue not in available:  # phòng khi Literal thay đổi
        raise HTTPException(status_code=422, detail="Bộ lọc vấn đề không hợp lệ.")
    try:
        return list_admin_data_quality_stocks(
            db,
            issue=issue,
            exchange=exchange,
            status=status,
            search=search,
            page=page,
            page_size=page_size,
        )
    except AdminActionError as exc:
        raise _http_error(exc)
