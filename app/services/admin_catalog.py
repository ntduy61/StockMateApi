"""Quản lý cổ phiếu cho trang quản trị (ADMIN03 / TASK 01).

Nguyên tắc:

- **Dữ liệu thật** từ bảng ``stocks`` — tìm kiếm/lọc/phân trang ở backend (SQL).
- **Chỉ sửa thông tin cơ bản được phép**: tên, ngành, loại hình doanh nghiệp,
  ngày niêm yết, website, mô tả. Không sửa ``symbol``/``exchange``/giá/trạng thái
  qua API sửa (trạng thái có API riêng kèm xác nhận ở UI).
- **Kích hoạt / vô hiệu hóa** chỉ đổi ``status`` (soft) — **không xóa cứng** mã
  cổ phiếu hay dữ liệu liên quan (``stock_prices``, ``stock_financials``…).
- **Audit bắt buộc cùng transaction** (ADMIN03 / TASK 00): thao tác thay đổi dữ
  liệu + ghi ``admin_audit_logs`` commit cùng nhau; audit lỗi ⇒ rollback + 503.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.models import Stock, StockFinancial, StockPrice, StockValuation
from app.services.admin_audit import (
    ACTION_STOCK_ACTIVATE,
    ACTION_STOCK_DEACTIVATE,
    ACTION_STOCK_UPDATE,
    record_admin_audit,
)
from app.services.admin_common import (
    AdminActionError,
    audited_transaction,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.admin_dashboard import iso_date, iso_datetime, utcnow_naive
from app.services.admin_users import DEFAULT_PAGE_SIZE

logger = logging.getLogger(__name__)

#: Sàn giao dịch hỗ trợ lọc (``all`` = tất cả).
EXCHANGE_VALUES = ("all", "HOSE", "HNX", "UPCOM")
#: Trạng thái mã cổ phiếu hỗ trợ lọc.
STOCK_STATUS_VALUES = ("all", "active", "inactive")
#: Cột được phép sắp xếp (whitelist — không nhận tên cột từ client).
SORT_FIELDS = {
    "symbol": Stock.symbol,
    "name": Stock.name,
    "exchange": Stock.exchange,
    "industry": Stock.industry,
    "status": Stock.status,
    "updated_at": Stock.updated_at,
    "id": Stock.id,
}
#: Trường được phép sửa qua API quản trị.
UPDATABLE_FIELDS = (
    "name",
    "industry",
    "company_type",
    "listed_date",
    "website",
    "description",
)
#: Giới hạn độ dài theo cột trong DB (chặn dữ liệu vượt cột trước khi ghi).
FIELD_MAX_LENGTHS = {
    "name": 255,
    "industry": 150,
    "company_type": 50,
    "website": 255,
    "description": 2000,
}
STATUS_ACTIVE = "active"
STATUS_INACTIVE = "inactive"


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def serialize_admin_stock(stock: Stock) -> dict[str, Any]:
    """Thông tin cổ phiếu cho danh sách/chi tiết (không chứa dữ liệu nhạy cảm)."""
    return {
        "id": int(stock.id),
        "symbol": stock.symbol,
        "name": stock.name,
        "exchange": stock.exchange,
        "industry": stock.industry,
        "company_type": stock.company_type,
        "status": stock.status,
        "listed_date": iso_date(stock.listed_date),
        "website": stock.website,
        "reference_price": _to_float(stock.reference_price),
        "current_price": _to_float(stock.current_price),
        "change_percent": _to_float(stock.change_percent),
        "created_at": iso_datetime(stock.created_at),
        "updated_at": iso_datetime(stock.updated_at),
    }


def _stock_filters(
    *,
    search: str | None,
    exchange: str,
    industry: str | None,
    status: str,
) -> list[Any]:
    conditions: list[Any] = []
    term = (search or "").strip()
    if term:
        pattern = f"%{escape_like(term)}%"
        conditions.append(
            or_(
                Stock.symbol.ilike(pattern, escape="\\"),
                Stock.name.ilike(pattern, escape="\\"),
                Stock.industry.ilike(pattern, escape="\\"),
            )
        )
    if exchange and exchange != "all":
        conditions.append(func.upper(Stock.exchange) == exchange.upper())
    industry_term = (industry or "").strip()
    if industry_term and industry_term.lower() != "all":
        conditions.append(Stock.industry == industry_term)
    if status in {"active", "inactive"}:
        conditions.append(Stock.status == status)
    return conditions


def list_admin_stocks(
    db: Session,
    *,
    search: str | None = None,
    exchange: str = "all",
    industry: str | None = None,
    status: str = "all",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    sort_by: str = "symbol",
    sort_order: Literal["asc", "desc"] = "asc",
) -> dict[str, Any]:
    """Danh sách mã cổ phiếu từ DB: tìm kiếm, lọc sàn/ngành/trạng thái, phân trang."""
    safe_page, safe_size = clamp_page(page, page_size)
    conditions = _stock_filters(
        search=search,
        exchange=exchange if exchange in EXCHANGE_VALUES else "all",
        industry=industry,
        status=status if status in STOCK_STATUS_VALUES else "all",
    )

    count_stmt = select(func.count(Stock.id))
    if conditions:
        count_stmt = count_stmt.where(*conditions)
    total = int(db.scalar(count_stmt) or 0)

    column = SORT_FIELDS.get(sort_by, Stock.symbol)
    order = column.desc() if sort_order == "desc" else column.asc()

    stmt = select(Stock)
    if conditions:
        stmt = stmt.where(*conditions)
    stmt = (
        stmt.order_by(order, Stock.id.asc())
        .offset((safe_page - 1) * safe_size)
        .limit(safe_size)
    )
    rows = list(db.scalars(stmt).all())
    return {
        "items": [serialize_admin_stock(row) for row in rows],
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": total_pages(total, safe_size),
    }


def get_admin_stock_facets(db: Session) -> dict[str, Any]:
    """Giá trị bộ lọc thật từ DB (sàn, ngành, trạng thái + số lượng)."""
    exchange_rows = db.execute(
        select(Stock.exchange, func.count(Stock.id))
        .group_by(Stock.exchange)
        .order_by(Stock.exchange)
    ).all()
    industry_rows = db.execute(
        select(Stock.industry, func.count(Stock.id))
        .where(Stock.industry.is_not(None), Stock.industry != "")
        .group_by(Stock.industry)
        .order_by(Stock.industry)
    ).all()
    status_rows = db.execute(
        select(Stock.status, func.count(Stock.id)).group_by(Stock.status)
    ).all()
    return {
        "exchanges": [
            {"value": str(value or ""), "count": int(count)}
            for value, count in exchange_rows
            if value
        ],
        "industries": [
            {"value": str(value), "count": int(count)} for value, count in industry_rows
        ],
        "statuses": [
            {"value": str(value or ""), "count": int(count)}
            for value, count in status_rows
        ],
    }


def _get_stock_or_404(db: Session, stock_id: int) -> Stock:
    stock = db.get(Stock, int(stock_id))
    if stock is None:
        raise AdminActionError(404, "Không tìm thấy cổ phiếu.")
    return stock


def _safe_one(db: Session, stmt: Any) -> Any:
    """Chạy truy vấn thống kê an toàn: bảng thiếu/lỗi ⇒ ``None`` (không 500)."""
    try:
        return db.execute(stmt).one()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê độ phủ dữ liệu cổ phiếu")
        return None


def _stock_coverage(db: Session, stock: Stock) -> dict[str, Any]:
    """Độ phủ dữ liệu của mã (chỉ đọc, các phép đếm có index theo stock_id)."""
    price_row = _safe_one(
        db,
        select(
            func.count(StockPrice.id),
            func.min(StockPrice.trading_date),
            func.max(StockPrice.trading_date),
        ).where(StockPrice.stock_id == stock.id),
    )
    financial_row = _safe_one(
        db,
        select(
            func.count(StockFinancial.id),
            func.max(StockFinancial.period_end),
        ).where(StockFinancial.stock_id == stock.id),
    )
    valuation_row = _safe_one(
        db,
        select(
            func.count(StockValuation.id),
            func.max(StockValuation.valuation_date),
        ).where(StockValuation.stock_id == stock.id),
    )
    try:
        metrics_row = db.execute(
            text(
                "SELECT COUNT(*), MIN(fiscal_year), MAX(fiscal_year) "
                "FROM stock_financial_metrics WHERE symbol = :symbol"
            ),
            {"symbol": stock.symbol},
        ).one()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê chỉ tiêu tài chính của %s", stock.symbol)
        metrics_row = None
    return {
        "price_records": int(price_row[0] or 0) if price_row else 0,
        "first_trading_date": iso_date(price_row[1]) if price_row else None,
        "latest_trading_date": iso_date(price_row[2]) if price_row else None,
        "financial_periods": int(financial_row[0] or 0) if financial_row else 0,
        "latest_financial_period": iso_date(financial_row[1]) if financial_row else None,
        "valuation_records": int(valuation_row[0] or 0) if valuation_row else 0,
        "latest_valuation_date": iso_date(valuation_row[1]) if valuation_row else None,
        "financial_metric_records": int(metrics_row[0] or 0) if metrics_row else 0,
        "financial_metric_first_year": (
            int(metrics_row[1]) if metrics_row and metrics_row[1] is not None else None
        ),
        "financial_metric_last_year": (
            int(metrics_row[2]) if metrics_row and metrics_row[2] is not None else None
        ),
    }


def get_admin_stock_detail(db: Session, stock_id: int) -> dict[str, Any]:
    """Chi tiết doanh nghiệp: thông tin đầy đủ + độ phủ dữ liệu liên quan."""
    stock = _get_stock_or_404(db, stock_id)
    payload = serialize_admin_stock(stock)
    payload.update(
        {
            "url_logo": stock.url_logo,
            "description": stock.description,
            "icb_code1": stock.icb_code1,
            "icb_name1": stock.icb_name1,
            "icb_code2": stock.icb_code2,
            "icb_name2": stock.icb_name2,
            "icb_code3": stock.icb_code3,
            "icb_name3": stock.icb_name3,
            "icb_code4": stock.icb_code4,
            "icb_name4": stock.icb_name4,
            "coverage": _stock_coverage(db, stock),
        }
    )
    return payload


def _normalize_stock_field(field: str, raw: Any) -> Any:
    """Chuẩn hoá + kiểm tra 1 trường được phép sửa (lỗi ⇒ 400, không ghi DB)."""
    if field == "listed_date":
        if raw is None or raw == "":
            return None
        if isinstance(raw, datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        try:
            return date.fromisoformat(str(raw).strip()[:10])
        except ValueError:
            raise AdminActionError(400, "Ngày niêm yết không hợp lệ (định dạng YYYY-MM-DD).")

    max_length = FIELD_MAX_LENGTHS[field]
    if raw is None:
        if field == "name":
            raise AdminActionError(400, "Tên cổ phiếu không được để trống.")
        return None
    value = str(raw).strip()
    if not value:
        if field == "name":
            raise AdminActionError(400, "Tên cổ phiếu không được để trống.")
        return None
    if len(value) > max_length:
        raise AdminActionError(400, f"Trường {field} tối đa {max_length} ký tự.")
    if field == "website":
        lowered = value.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            raise AdminActionError(400, "Website phải bắt đầu bằng http:// hoặc https://.")
    return value


def update_admin_stock(
    db: Session,
    *,
    admin: Any,
    stock_id: int,
    fields: dict[str, Any],
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Sửa thông tin cơ bản của mã cổ phiếu (chỉ trường trong ``UPDATABLE_FIELDS``)."""
    stock = _get_stock_or_404(db, stock_id)
    changes: dict[str, dict[str, Any]] = {}

    for field, raw in (fields or {}).items():
        if field not in UPDATABLE_FIELDS:
            continue  # Bỏ qua trường không được phép (symbol, exchange, status, giá…)
        new_value = _normalize_stock_field(field, raw)
        current = getattr(stock, field)
        current_cmp = current.date() if isinstance(current, datetime) else current
        if new_value == current_cmp:
            continue
        if field == "listed_date":
            changes[field] = {"from": iso_date(current_cmp), "to": iso_date(new_value)}
        else:
            changes[field] = {"from": current_cmp, "to": new_value}
        setattr(stock, field, new_value)

    if not changes:
        return {"stock": serialize_admin_stock(stock), "changed_fields": [], "changed": False}

    stock.updated_at = utcnow_naive()
    with audited_transaction(db):
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_STOCK_UPDATE,
            target_username=stock.symbol,
            metadata={
                "stock_id": int(stock.id),
                "symbol": stock.symbol,
                "changes": changes,
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    db.refresh(stock)
    return {
        "stock": serialize_admin_stock(stock),
        "changed_fields": sorted(changes),
        "changed": True,
    }


def set_admin_stock_active(
    db: Session,
    *,
    admin: Any,
    stock_id: int,
    active: bool,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Kích hoạt / vô hiệu hóa mã cổ phiếu (soft — KHÔNG xóa cứng dữ liệu).

    Idempotent: trạng thái đã đúng ⇒ ``changed=False`` và không ghi audit.
    """
    stock = _get_stock_or_404(db, stock_id)
    target_status = STATUS_ACTIVE if active else STATUS_INACTIVE
    action = ACTION_STOCK_ACTIVATE if active else ACTION_STOCK_DEACTIVATE

    if (stock.status or "") == target_status:
        return {
            "stock": serialize_admin_stock(stock),
            "changed": False,
            "action": action,
            "status": stock.status,
        }

    previous = stock.status
    stock.status = target_status
    stock.updated_at = utcnow_naive()
    with audited_transaction(db):
        record_admin_audit(
            db,
            admin=admin,
            action=action,
            target_username=stock.symbol,
            metadata={
                "stock_id": int(stock.id),
                "symbol": stock.symbol,
                "status": target_status,
                "previous_status": previous,
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    db.refresh(stock)
    return {
        "stock": serialize_admin_stock(stock),
        "changed": True,
        "action": action,
        "status": stock.status,
    }


__all__ = [
    "EXCHANGE_VALUES",
    "FIELD_MAX_LENGTHS",
    "SORT_FIELDS",
    "STOCK_STATUS_VALUES",
    "UPDATABLE_FIELDS",
    "get_admin_stock_detail",
    "get_admin_stock_facets",
    "list_admin_stocks",
    "serialize_admin_stock",
    "set_admin_stock_active",
    "update_admin_stock",
]
