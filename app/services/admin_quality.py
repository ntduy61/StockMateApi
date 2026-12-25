"""Kiểm tra chất lượng dữ liệu — CHỈ ĐỌC (ADMIN03 / TASK 04).

Phạm vi:

- Thống kê cổ phiếu **chưa có giá**, **thiếu báo cáo tài chính**, thiếu chỉ tiêu/
  định giá.
- Phát hiện **dữ liệu quá hạn cập nhật** (giá / báo cáo tài chính), dữ liệu
  **trùng** và **giá trị không hợp lệ**.
- Danh sách theo từng mã + bộ lọc để xác định **mã cần đồng bộ lại**.
- **Không có scheduler / đồng bộ tự động** trong phase này; mọi endpoint chỉ đọc
  và không sửa dữ liệu.

Hiệu năng (VPS 2GB): các phép đếm toàn bộ dùng SQL gộp + cache in-process TTL
ngắn (``ADMIN_DATA_QUALITY_CACHE_TTL_SECONDS``); danh sách dùng
``EXISTS``/``NOT EXISTS``/subquery vô hướng trên index sẵn có và phân trang
backend ⇒ mỗi trang chỉ tính thống kê cho đúng các mã trong trang đó.
Tương thích MariaDB 10.1.48 (không CTE/window function).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, bindparam, func, not_, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.cache import build_cache_key, get_cache
from app.core.config import get_settings
from app.models.models import Stock, StockFinancial, StockPrice, StockValuation
from app.services.admin_common import (
    AdminActionError,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.admin_dashboard import iso_date, iso_datetime, normalize_date, utcnow_naive
from app.services.admin_users import DEFAULT_PAGE_SIZE

logger = logging.getLogger(__name__)

#: Bộ lọc "vấn đề" hợp lệ cho danh sách chất lượng dữ liệu.
ISSUE_VALUES = (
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
)
EXCHANGE_VALUES = ("all", "HOSE", "HNX", "UPCOM")
STATUS_VALUES = ("all", "active", "inactive")
#: Vấn đề khiến mã cần được đồng bộ lại (khi có scheduler ở phase sau).
NEEDS_SYNC_ISSUES = (
    "no_prices",
    "stale_prices",
    "invalid_prices",
    "no_financials",
    "stale_financials",
)
DEFAULT_STALE_PRICE_DAYS = 10
DEFAULT_STALE_FINANCIAL_DAYS = 60
DEFAULT_CACHE_TTL_SECONDS = 60

#: Điều kiện "giá trị giá không hợp lệ" (dùng lại cho SQL thô).
_INVALID_PRICE_CONDITION = (
    "(close_price <= 0 OR high_price < low_price "
    "OR (open_price IS NOT NULL AND (open_price > high_price OR open_price < low_price)) "
    "OR close_price > high_price OR close_price < low_price)"
)


def _settings_int(name: str, default: int) -> int:
    try:
        value = getattr(get_settings(), name, default)
        return int(value) if value is not None else default
    except Exception:  # noqa: BLE001
        return default


def stale_price_days() -> int:
    return max(1, _settings_int("ADMIN_DATA_STALE_PRICE_DAYS", DEFAULT_STALE_PRICE_DAYS))


def stale_financial_days() -> int:
    return max(
        1, _settings_int("ADMIN_DATA_STALE_FINANCIAL_DAYS", DEFAULT_STALE_FINANCIAL_DAYS)
    )


def _to_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _date_value(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    return normalize_date(value)


def _safe_scalar(db: Session, stmt: Any, params: dict[str, Any] | None = None) -> int | None:
    try:
        value = db.execute(stmt, params or {}).scalar()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được một phần thống kê chất lượng dữ liệu")
        return None
    return _to_int(value)


def _invalid_price_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"({prefix}close_price <= 0 OR {prefix}high_price < {prefix}low_price "
        f"OR ({prefix}open_price IS NOT NULL AND ({prefix}open_price > {prefix}high_price "
        f"OR {prefix}open_price < {prefix}low_price)) "
        f"OR {prefix}close_price > {prefix}high_price OR {prefix}close_price < {prefix}low_price)"
    )


def _main_summary_sql() -> Any:
    invalid = _invalid_price_sql()
    invalid_p3 = _invalid_price_sql("p3")
    return text(
        f"""
        SELECT
            (SELECT COUNT(*) FROM stocks),
            (SELECT COUNT(*) FROM stocks WHERE status = 'active'),
            (SELECT COUNT(*) FROM stock_prices),
            (SELECT MAX(trading_date) FROM stock_prices),
            (SELECT COUNT(*) FROM stock_prices
              WHERE open_price IS NULL OR high_price IS NULL OR low_price IS NULL),
            (SELECT COUNT(*) FROM stock_prices WHERE volume = 0),
            (SELECT COUNT(*) FROM stock_prices WHERE {invalid}),
            (SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS
                (SELECT 1 FROM stock_prices p WHERE p.stock_id = s.id)),
            (SELECT COUNT(*) FROM stocks s
              WHERE EXISTS (SELECT 1 FROM stock_prices p WHERE p.stock_id = s.id)
                AND (SELECT MAX(p2.trading_date) FROM stock_prices p2
                      WHERE p2.stock_id = s.id) < :price_cutoff),
            (SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS
                (SELECT 1 FROM stock_financials f WHERE f.stock_id = s.id)),
            (SELECT COUNT(*) FROM stocks s
              WHERE EXISTS (SELECT 1 FROM stock_financials f WHERE f.stock_id = s.id)
                AND (SELECT MAX(f2.updated_at) FROM stock_financials f2
                      WHERE f2.stock_id = s.id) < :financial_cutoff),
            (SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS
                (SELECT 1 FROM stock_valuations v WHERE v.stock_id = s.id)),
            (SELECT MAX(updated_at) FROM stock_financials),
            (SELECT MAX(updated_at) FROM stock_valuations),
            (SELECT COUNT(*) FROM stocks s
              WHERE NOT EXISTS (SELECT 1 FROM stock_prices p WHERE p.stock_id = s.id)
                 OR (SELECT MAX(p2.trading_date) FROM stock_prices p2
                      WHERE p2.stock_id = s.id) < :price_cutoff
                 OR EXISTS (SELECT 1 FROM stock_prices p3
                             WHERE p3.stock_id = s.id AND {invalid_p3})
                 OR NOT EXISTS (SELECT 1 FROM stock_financials f WHERE f.stock_id = s.id)
                 OR (SELECT MAX(f2.updated_at) FROM stock_financials f2
                      WHERE f2.stock_id = s.id) < :financial_cutoff)
        """
    )


def _compute_quality_summary(
    db: Session, price_cutoff: date, financial_cutoff: datetime
) -> dict[str, Any]:
    params = {"price_cutoff": price_cutoff, "financial_cutoff": financial_cutoff}
    row = None
    try:
        row = db.execute(_main_summary_sql(), params).one()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê chất lượng dữ liệu chính")
    values = [row[i] if row is not None else None for i in range(15)]

    extras = {
        "duplicate_price_groups": _safe_scalar(
            db,
            text(
                "SELECT COUNT(*) FROM ("
                "SELECT stock_id, trading_date, COUNT(*) AS c FROM stock_prices "
                "GROUP BY stock_id, trading_date HAVING COUNT(*) > 1) dup"
            ),
        ),
        "stocks_without_metrics": _safe_scalar(
            db,
            text(
                "SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS "
                "(SELECT 1 FROM stock_financial_metrics m WHERE m.symbol = s.symbol)"
            ),
        ),
        "duplicate_metric_groups": _safe_scalar(
            db,
            text(
                "SELECT COUNT(*) FROM ("
                "SELECT symbol, fiscal_year, fiscal_quarter, metric_code, source, COUNT(*) AS c "
                "FROM stock_financial_metrics GROUP BY symbol, fiscal_year, fiscal_quarter, "
                "metric_code, source HAVING COUNT(*) > 1) dup"
            ),
        ),
        "metrics_missing_data_time": _safe_scalar(
            db, text("SELECT COUNT(*) FROM stock_financial_metrics WHERE data_time IS NULL")
        ),
        "metrics_unknown_codes": _safe_scalar(
            db,
            text(
                "SELECT COUNT(*) FROM stock_financial_metrics m "
                "LEFT JOIN financial_metric_definitions d ON d.code = m.metric_code "
                "WHERE d.code IS NULL"
            ),
        ),
        "financials_missing_eps": _safe_scalar(
            db, text("SELECT COUNT(*) FROM stock_financials WHERE eps IS NULL")
        ),
        "financials_missing_revenue": _safe_scalar(
            db, text("SELECT COUNT(*) FROM stock_financials WHERE revenue IS NULL")
        ),
        "financials_missing_net_profit": _safe_scalar(
            db, text("SELECT COUNT(*) FROM stock_financials WHERE net_profit IS NULL")
        ),
    }

    return {
        "stocks_total": _to_int(values[0]),
        "stocks_active": _to_int(values[1]),
        "price_records": _to_int(values[2]),
        "latest_trading_date": iso_date(values[3]),
        "missing_ohlc_rows": _to_int(values[4]),
        "zero_volume_rows": _to_int(values[5]),
        "invalid_price_rows": _to_int(values[6]),
        "stocks_without_prices": _to_int(values[7]),
        "stocks_stale_prices": _to_int(values[8]),
        "stocks_without_financials": _to_int(values[9]),
        "stocks_stale_financials": _to_int(values[10]),
        "stocks_without_valuations": _to_int(values[11]),
        "latest_financial_update": iso_datetime(values[12]),
        "latest_valuation_update": iso_datetime(values[13]),
        "stocks_needing_sync": _to_int(values[14]),
        **extras,
    }


def _cached(key_suffix: str, compute, ttl: int) -> Any:
    if ttl <= 0:
        return compute()
    key = build_cache_key("admin", scope=key_suffix)
    try:
        lookup = get_cache().get_or_set(key, compute, ttl=ttl)
        return lookup.value
    except Exception:  # noqa: BLE001
        logger.warning("Không đọc được cache cho %s", key_suffix)
        return compute()


_SUMMARY_ISSUES: tuple[tuple[str, str, str], ...] = (
    ("stocks_without_prices", "Cổ phiếu chưa có dữ liệu giá", "danger"),
    ("stocks_stale_prices", "Cổ phiếu có giá quá hạn cập nhật", "warning"),
    ("stocks_without_financials", "Cổ phiếu thiếu báo cáo tài chính", "danger"),
    ("stocks_stale_financials", "Báo cáo tài chính quá hạn cập nhật", "warning"),
    ("stocks_without_metrics", "Cổ phiếu thiếu chỉ tiêu tài chính", "warning"),
    ("stocks_without_valuations", "Cổ phiếu thiếu dữ liệu định giá", "warning"),
    ("duplicate_price_groups", "Nhóm bản ghi giá bị trùng", "danger"),
    ("invalid_price_rows", "Bản ghi giá có giá trị không hợp lệ", "danger"),
    ("missing_ohlc_rows", "Bản ghi giá thiếu OHLC", "warning"),
    ("zero_volume_rows", "Phiên có khối lượng bằng 0", "warning"),
    ("duplicate_metric_groups", "Nhóm chỉ tiêu tài chính bị trùng", "warning"),
    ("metrics_missing_data_time", "Chỉ tiêu thiếu thời điểm dữ liệu", "warning"),
    ("metrics_unknown_codes", "Mã chỉ tiêu không có định nghĩa", "warning"),
    ("financials_missing_eps", "Báo cáo thiếu EPS", "warning"),
    ("financials_missing_revenue", "Báo cáo thiếu doanh thu", "warning"),
    ("financials_missing_net_profit", "Báo cáo thiếu lợi nhuận ròng", "warning"),
)


def get_admin_data_quality_summary(
    db: Session, *, now: datetime | None = None
) -> dict[str, Any]:
    """Tổng quan chất lượng dữ liệu toàn hệ thống (chỉ đọc, có cache TTL ngắn)."""
    current = now or utcnow_naive()
    today = current.date()
    price_days = stale_price_days()
    financial_days = stale_financial_days()
    price_cutoff = today - timedelta(days=price_days)
    financial_cutoff = datetime.combine(
        today - timedelta(days=financial_days), datetime.min.time()
    )
    ttl = _settings_int("ADMIN_DATA_QUALITY_CACHE_TTL_SECONDS", DEFAULT_CACHE_TTL_SECONDS)
    cache_key = (
        f"data_quality:{price_cutoff.isoformat()}:{financial_cutoff.date().isoformat()}"
    )
    counts = _cached(
        cache_key,
        lambda: _compute_quality_summary(db, price_cutoff, financial_cutoff),
        ttl,
    )
    if not isinstance(counts, dict):
        counts = _compute_quality_summary(db, price_cutoff, financial_cutoff)

    latest = counts.get("latest_trading_date")
    latest_date = _date_value(latest)
    age_days = (today - latest_date).days if latest_date else None

    issues: list[dict[str, Any]] = []
    for code, label, level in _SUMMARY_ISSUES:
        value = counts.get(code)
        if value:
            issues.append({"code": code, "label": label, "count": int(value), "level": level})

    return {
        "generated_at": current.isoformat() + "Z",
        "thresholds": {
            "stale_price_days": price_days,
            "stale_financial_days": financial_days,
            "price_cutoff": price_cutoff.isoformat(),
            "financial_cutoff": financial_cutoff.isoformat(),
        },
        **counts,
        "latest_data_age_days": age_days,
        "stale_prices": age_days is None or age_days > price_days,
        "issues": issues,
        "auto_sync_enabled": False,
        "read_only": True,
    }


def _quality_conditions(
    *,
    issue: str,
    price_cutoff: date,
    financial_cutoff: datetime,
) -> list[Any]:
    """Điều kiện lọc theo "vấn đề" — dùng EXISTS/NOT EXISTS/subquery trên index sẵn có."""
    price_exists = select(StockPrice.id).where(StockPrice.stock_id == Stock.id).exists()
    latest_price = (
        select(func.max(StockPrice.trading_date))
        .where(StockPrice.stock_id == Stock.id)
        .scalar_subquery()
    )
    invalid_price_exists = (
        select(StockPrice.id)
        .where(StockPrice.stock_id == Stock.id, text(_invalid_price_sql()))
        .exists()
    )
    financial_exists = (
        select(StockFinancial.id).where(StockFinancial.stock_id == Stock.id).exists()
    )
    latest_financial_update = (
        select(func.max(StockFinancial.updated_at))
        .where(StockFinancial.stock_id == Stock.id)
        .scalar_subquery()
    )
    valuation_exists = (
        select(StockValuation.id).where(StockValuation.stock_id == Stock.id).exists()
    )
    no_prices = not_(price_exists)
    stale_prices = and_(price_exists, latest_price < price_cutoff)
    invalid_prices = invalid_price_exists
    no_financials = not_(financial_exists)
    stale_financials = and_(financial_exists, latest_financial_update < financial_cutoff)
    no_metrics = text(
        "NOT EXISTS (SELECT 1 FROM stock_financial_metrics m "
        "WHERE m.symbol = stocks.symbol)"
    )
    no_valuations = not_(valuation_exists)
    invalid_values = or_(
        func.trim(func.coalesce(Stock.symbol, "")) == "",
        func.trim(func.coalesce(Stock.name, "")) == "",
    )
    needs_sync = or_(
        no_prices, stale_prices, invalid_prices, no_financials, stale_financials
    )
    ok = not_(
        or_(
            no_prices,
            stale_prices,
            invalid_prices,
            no_financials,
            stale_financials,
            invalid_values,
        )
    )

    mapping = {
        "no_prices": [no_prices],
        "stale_prices": [stale_prices],
        "invalid_prices": [invalid_prices],
        "no_financials": [no_financials],
        "stale_financials": [stale_financials],
        "no_metrics": [no_metrics],
        "no_valuations": [no_valuations],
        "invalid_values": [invalid_values],
        "needs_sync": [needs_sync],
        "ok": [ok],
    }
    return mapping.get(issue, [])


def list_admin_data_quality_stocks(
    db: Session,
    *,
    issue: str = "all",
    exchange: str = "all",
    status: str = "all",
    search: str | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Danh sách chất lượng dữ liệu theo từng mã (phân trang backend)."""
    current = now or utcnow_naive()
    today = current.date()
    price_days = stale_price_days()
    financial_days = stale_financial_days()
    price_cutoff = today - timedelta(days=price_days)
    financial_cutoff = datetime.combine(
        today - timedelta(days=financial_days), datetime.min.time()
    )
    safe_issue = issue if issue in ISSUE_VALUES else "all"
    safe_page, safe_size = clamp_page(page, page_size)

    conditions: list[Any] = []
    term = (search or "").strip()
    if term:
        pattern = f"%{escape_like(term)}%"
        conditions.append(
            or_(
                Stock.symbol.ilike(pattern, escape="\\"),
                Stock.name.ilike(pattern, escape="\\"),
            )
        )
    if exchange and exchange != "all":
        conditions.append(func.upper(Stock.exchange) == exchange.upper())
    if status in {"active", "inactive"}:
        conditions.append(Stock.status == status)
    conditions.extend(
        _quality_conditions(
            issue=safe_issue,
            price_cutoff=price_cutoff,
            financial_cutoff=financial_cutoff,
        )
    )

    try:
        total = int(db.scalar(select(func.count(Stock.id)).where(*conditions)) or 0)
    except SQLAlchemyError:
        db.rollback()
        raise AdminActionError(
            503,
            "Không truy vấn được dữ liệu chất lượng (bảng dữ liệu liên quan chưa sẵn sàng).",
        ) from None

    price_count = (
        select(func.count(StockPrice.id))
        .where(StockPrice.stock_id == Stock.id)
        .scalar_subquery()
    )
    price_min = (
        select(func.min(StockPrice.trading_date))
        .where(StockPrice.stock_id == Stock.id)
        .scalar_subquery()
    )
    price_max = (
        select(func.max(StockPrice.trading_date))
        .where(StockPrice.stock_id == Stock.id)
        .scalar_subquery()
    )
    invalid_price_count = (
        select(func.count(StockPrice.id))
        .where(StockPrice.stock_id == Stock.id, text(_invalid_price_sql()))
        .scalar_subquery()
    )
    financial_count = (
        select(func.count(StockFinancial.id))
        .where(StockFinancial.stock_id == Stock.id)
        .scalar_subquery()
    )
    financial_max_period = (
        select(func.max(StockFinancial.period_end))
        .where(StockFinancial.stock_id == Stock.id)
        .scalar_subquery()
    )
    financial_updated = (
        select(func.max(StockFinancial.updated_at))
        .where(StockFinancial.stock_id == Stock.id)
        .scalar_subquery()
    )
    valuation_count = (
        select(func.count(StockValuation.id))
        .where(StockValuation.stock_id == Stock.id)
        .scalar_subquery()
    )

    rows = db.execute(
        select(
            Stock.id,
            Stock.symbol,
            Stock.name,
            Stock.exchange,
            Stock.status,
            price_count.label("price_records"),
            price_min.label("first_trading_date"),
            price_max.label("latest_trading_date"),
            invalid_price_count.label("invalid_price_rows"),
            financial_count.label("financial_periods"),
            financial_max_period.label("latest_financial_period"),
            financial_updated.label("latest_financial_update"),
            valuation_count.label("valuation_records"),
        )
        .where(*conditions)
        .order_by(Stock.symbol.asc(), Stock.id.asc())
        .offset((safe_page - 1) * safe_size)
        .limit(safe_size)
    ).all()

    # Thống kê chỉ tiêu tài chính cho đúng các mã trong trang (bảng có thể vắng).
    symbols = [str(row.symbol) for row in rows]
    metrics_map: dict[str, tuple[int, Any]] = {}
    metrics_available = False
    if symbols:
        try:
            metric_rows = db.execute(
                text(
                    "SELECT symbol, COUNT(*), MAX(data_time) FROM stock_financial_metrics "
                    "WHERE symbol IN :symbols GROUP BY symbol"
                ).bindparams(bindparam("symbols", expanding=True)),
                {"symbols": symbols},
            ).all()
            metrics_map = {
                str(symbol): (int(count or 0), last_time)
                for symbol, count, last_time in metric_rows
            }
            metrics_available = True
        except SQLAlchemyError:
            db.rollback()
            metrics_map = {}

    items: list[dict[str, Any]] = []
    for row in rows:
        price_records = int(row.price_records or 0)
        latest_price = _date_value(row.latest_trading_date)
        price_age_days = (today - latest_price).days if latest_price else None
        first_price = _date_value(row.first_trading_date)
        financial_periods = int(row.financial_periods or 0)
        latest_financial_update = _date_value(row.latest_financial_update)
        financial_age_days = (
            (today - latest_financial_update).days if latest_financial_update else None
        )
        invalid_price_rows = int(row.invalid_price_rows or 0)
        valuation_records = int(row.valuation_records or 0)
        metrics_info = metrics_map.get(str(row.symbol))
        metric_records = (
            metrics_info[0] if metrics_info is not None else (0 if metrics_available else None)
        )
        latest_metric_time = metrics_info[1] if metrics_info is not None else None

        issues: list[str] = []
        if not (row.symbol or "").strip() or not (row.name or "").strip():
            issues.append("invalid_values")
        if price_records == 0:
            issues.append("no_prices")
        elif price_age_days is not None and price_age_days > price_days:
            issues.append("stale_prices")
        if invalid_price_rows > 0:
            issues.append("invalid_prices")
        if financial_periods == 0:
            issues.append("no_financials")
        elif financial_age_days is not None and financial_age_days > financial_days:
            issues.append("stale_financials")
        if metric_records == 0:
            issues.append("no_metrics")
        if valuation_records == 0:
            issues.append("no_valuations")
        needs_sync = any(code in NEEDS_SYNC_ISSUES for code in issues)

        items.append(
            {
                "id": int(row.id),
                "symbol": row.symbol,
                "name": row.name,
                "exchange": row.exchange,
                "status": row.status,
                "price_records": price_records,
                "first_trading_date": iso_date(first_price),
                "latest_trading_date": iso_date(latest_price),
                "price_age_days": price_age_days,
                "invalid_price_rows": invalid_price_rows,
                "financial_periods": financial_periods,
                "latest_financial_period": iso_date(row.latest_financial_period),
                "latest_financial_update": iso_datetime(row.latest_financial_update),
                "financial_age_days": financial_age_days,
                "metric_records": metric_records,
                "latest_metric_time": iso_datetime(latest_metric_time),
                "valuation_records": valuation_records,
                "issues": issues,
                "needs_sync": needs_sync,
            }
        )

    return {
        "items": items,
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": total_pages(total, safe_size),
        "filters": {
            "issue": safe_issue,
            "available_issues": list(ISSUE_VALUES),
        },
        "thresholds": {
            "stale_price_days": price_days,
            "stale_financial_days": financial_days,
            "price_cutoff": price_cutoff.isoformat(),
            "financial_cutoff": financial_cutoff.isoformat(),
        },
        "read_only": True,
    }


__all__ = [
    "EXCHANGE_VALUES",
    "ISSUE_VALUES",
    "NEEDS_SYNC_ISSUES",
    "STATUS_VALUES",
    "get_admin_data_quality_summary",
    "list_admin_data_quality_stocks",
    "stale_financial_days",
    "stale_price_days",
]
