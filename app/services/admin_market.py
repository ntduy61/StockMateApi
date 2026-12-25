"""Dữ liệu thị trường — CHỈ ĐỌC (ADMIN03 / TASK 02).

Nguyên tắc:

- **Chỉ đọc** lịch sử OHLCV trong ``stock_prices``. Phase này **không** ghi đè,
  không sửa giá, không xóa bản ghi và không chạy đồng bộ tự động.
- **Giới hạn khoảng ngày** (mặc định 90 ngày, tối đa ``ADMIN_MARKET_MAX_RANGE_DAYS``)
  ⇒ mỗi request chỉ đọc dữ liệu của **một mã** trong khoảng đó (vài trăm dòng),
  không bao giờ nạp toàn bộ bảng giá vào RAM.
- **Phân trang backend** cho bảng OHLCV; biểu đồ được **downsample** tối đa
  ``ADMIN_MARKET_CHART_MAX_POINTS`` điểm.
- Truy vấn dùng index sẵn có ``(stock_id, trading_date)``; thống kê toàn bảng
  (đắt) được cache in-process TTL ngắn (``ADMIN_DATA_QUALITY_CACHE_TTL_SECONDS``).
- Tương thích MariaDB 10.1.48: không dùng CTE/window function; chỉ COUNT/SUM/
  GROUP BY + derived table.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.cache import build_cache_key, get_cache
from app.core.config import get_settings
from app.models.models import Stock, StockPrice
from app.services.admin_common import (
    AdminActionError,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.admin_dashboard import iso_date, normalize_date, utcnow_naive

logger = logging.getLogger(__name__)

#: Khoảng ngày mặc định khi client không truyền ``from_date``.
DEFAULT_RANGE_DAYS = 90
#: Biến động giá đóng cửa so với phiên trước bị coi là bất thường (%). 
ABNORMAL_CHANGE_PERCENT = 20.0
#: Số lượng ngày bất thường trả về tối đa (tránh payload lớn).
ABNORMAL_LIST_LIMIT = 20
#: Giá trị mặc định nếu settings thiếu (an toàn cho test).
DEFAULT_MAX_RANGE_DAYS = 730
DEFAULT_CHART_MAX_POINTS = 240
DEFAULT_CACHE_TTL_SECONDS = 60
SYMBOL_SEARCH_LIMIT = 50
MAX_SYMBOL_SEARCH_LIMIT = 100
PRICE_UNIT = "thousand_vnd"


def _settings_int(name: str, default: int) -> int:
    try:
        value = getattr(get_settings(), name, default)
        return int(value) if value is not None else default
    except Exception:  # noqa: BLE001 — thiếu cấu hình không làm hỏng API
        return default


def max_range_days() -> int:
    return max(31, _settings_int("ADMIN_MARKET_MAX_RANGE_DAYS", DEFAULT_MAX_RANGE_DAYS))


def chart_max_points() -> int:
    return max(20, _settings_int("ADMIN_MARKET_CHART_MAX_POINTS", DEFAULT_CHART_MAX_POINTS))


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def list_admin_market_symbols(
    db: Session,
    *,
    search: str | None = None,
    limit: int = SYMBOL_SEARCH_LIMIT,
) -> dict[str, Any]:
    """Danh sách mã cổ phiếu cho bộ chọn (nhẹ — chỉ bảng ``stocks``)."""
    safe_limit = max(1, min(MAX_SYMBOL_SEARCH_LIMIT, int(limit or SYMBOL_SEARCH_LIMIT)))
    stmt = select(Stock.id, Stock.symbol, Stock.name, Stock.exchange, Stock.status)
    term = (search or "").strip()
    if term:
        pattern = f"%{escape_like(term)}%"
        stmt = stmt.where(
            or_(
                Stock.symbol.ilike(pattern, escape="\\"),
                Stock.name.ilike(pattern, escape="\\"),
            )
        )
    rows = db.execute(stmt.order_by(Stock.symbol.asc()).limit(safe_limit)).all()
    return {
        "items": [
            {
                "id": int(row.id),
                "symbol": row.symbol,
                "name": row.name,
                "exchange": row.exchange,
                "status": row.status,
            }
            for row in rows
        ],
        "limit": safe_limit,
    }


def _cached(key_suffix: str, compute, ttl: int) -> Any:
    """Cache in-process an toàn (lỗi cache ⇒ tính trực tiếp)."""
    if ttl <= 0:
        return compute()
    key = build_cache_key("admin", scope=key_suffix)
    try:
        lookup = get_cache().get_or_set(key, compute, ttl=ttl)
        return lookup.value
    except Exception:  # noqa: BLE001
        logger.warning("Không đọc được cache cho %s", key_suffix)
        return compute()


#: Câu SQL thống kê toàn bảng giá trong MỘT lượt quét (MariaDB 10.1-compatible).
_TABLE_STATS_SQL = text(
    """
    SELECT
        COUNT(*) AS total,
        COUNT(DISTINCT stock_id) AS stocks_with_prices,
        MIN(trading_date) AS first_date,
        MAX(trading_date) AS last_date,
        SUM(CASE WHEN open_price IS NULL OR high_price IS NULL OR low_price IS NULL
                 THEN 1 ELSE 0 END) AS missing_ohlc,
        SUM(CASE WHEN volume = 0 THEN 1 ELSE 0 END) AS zero_volume,
        SUM(CASE WHEN close_price <= 0 OR high_price < low_price
                   OR (open_price IS NOT NULL
                       AND (open_price > high_price OR open_price < low_price))
                   OR close_price > high_price OR close_price < low_price
                 THEN 1 ELSE 0 END) AS invalid_rows
    FROM stock_prices
    """
)

_DUPLICATE_PRICE_SQL = text(
    """
    SELECT COUNT(*) FROM (
        SELECT stock_id, trading_date, COUNT(*) AS c
        FROM stock_prices
        GROUP BY stock_id, trading_date
        HAVING COUNT(*) > 1
    ) dup
    """
)

_STOCKS_WITHOUT_PRICES_SQL = text(
    """
    SELECT COUNT(*) FROM stocks s
    WHERE NOT EXISTS (SELECT 1 FROM stock_prices p WHERE p.stock_id = s.id)
    """
)


def _safe_scalar(db: Session, stmt: Any) -> int | None:
    try:
        value = db.execute(stmt).scalar()
    except SQLAlchemyError:
        db.rollback()
        return None
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return None


def _compute_market_overview_counts(db: Session) -> dict[str, Any]:
    """Đếm toàn bảng giá (chạy trong cache TTL ngắn — bảng giá có thể rất lớn)."""
    table: dict[str, Any] = {
        "total_records": None,
        "stocks_with_prices": None,
        "earliest_trading_date": None,
        "latest_trading_date": None,
        "missing_ohlc_rows": None,
        "zero_volume_rows": None,
        "invalid_rows": None,
    }
    try:
        row = db.execute(_TABLE_STATS_SQL).one()
        table = {
            "total_records": _to_int(row[0]),
            "stocks_with_prices": _to_int(row[1]),
            "earliest_trading_date": iso_date(row[2]),
            "latest_trading_date": iso_date(row[3]),
            "missing_ohlc_rows": _to_int(row[4]),
            "zero_volume_rows": _to_int(row[5]),
            "invalid_rows": _to_int(row[6]),
        }
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê bảng stock_prices")

    stocks = None
    stocks_active = None
    try:
        stocks = int(db.scalar(select(func.count(Stock.id))) or 0)
        stocks_active = int(
            db.scalar(select(func.count(Stock.id)).where(Stock.status == "active")) or 0
        )
    except SQLAlchemyError:
        db.rollback()

    return {
        **table,
        "duplicate_price_groups": _safe_scalar(db, _DUPLICATE_PRICE_SQL),
        "stocks_total": stocks,
        "stocks_active": stocks_active,
        "stocks_without_prices": _safe_scalar(db, _STOCKS_WITHOUT_PRICES_SQL),
    }


def get_admin_market_overview(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """Tổng quan dữ liệu giá toàn hệ thống (chỉ đọc, số liệu cache ngắn hạn)."""
    current = now or utcnow_naive()
    ttl = _settings_int("ADMIN_DATA_QUALITY_CACHE_TTL_SECONDS", DEFAULT_CACHE_TTL_SECONDS)
    counts = _cached("market_overview", lambda: _compute_market_overview_counts(db), ttl)
    if not isinstance(counts, dict):
        counts = _compute_market_overview_counts(db)

    latest = counts.get("latest_trading_date")
    age_days: int | None = None
    if latest:
        try:
            age_days = (current.date() - date.fromisoformat(str(latest))).days
        except ValueError:
            age_days = None
    threshold = _settings_int("ADMIN_DATA_STALE_PRICE_DAYS", 10)
    return {
        "generated_at": current.isoformat() + "Z",
        "price_unit": PRICE_UNIT,
        **counts,
        "latest_data_age_days": age_days,
        "stale_threshold_days": threshold,
        "stale": age_days is None or age_days > threshold,
        "read_only": True,
    }


def _is_invalid_price(open_price, high_price, low_price, close_price) -> bool:
    """Giá trị OHLC không hợp lệ (<=0, high < low, giá ngoài biên high/low)."""
    if close_price is None:
        return True
    close = float(close_price)
    if close <= 0:
        return True
    if high_price is not None and low_price is not None:
        high, low = float(high_price), float(low_price)
        if high < low:
            return True
        if open_price is not None and (float(open_price) > high or float(open_price) < low):
            return True
        if close > high or close < low:
            return True
    return False


def _downsample(points: list[dict[str, Any]], max_points: int) -> list[dict[str, Any]]:
    """Giảm số điểm biểu đồ (giữ điểm đầu/cuối, chia đều) để payload nhẹ."""
    total = len(points)
    if total <= max_points or max_points < 2:
        return points
    step = (total - 1) / (max_points - 1)
    picked: list[dict[str, Any]] = []
    last_index = -1
    for index in range(max_points):
        position = round(index * step)
        if position == last_index:
            continue
        picked.append(points[position])
        last_index = position
    return picked


def get_admin_market_history(
    db: Session,
    symbol: str,
    *,
    from_date: date | None = None,
    to_date: date | None = None,
    page: int = 1,
    page_size: int = 50,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Lịch sử OHLCV của MỘT mã trong khoảng ngày (chỉ đọc) + thống kê/kiểm tra.

    - Khoảng ngày mặc định: 90 ngày gần nhất; tối đa ``ADMIN_MARKET_MAX_RANGE_DAYS``.
    - Chỉ đọc dữ liệu của đúng mã đó trong khoảng (≤ vài trăm dòng) ⇒ không nạp
      toàn bộ bảng ``stock_prices`` vào RAM.
    - Bảng OHLCV phân trang backend; biểu đồ downsample tối đa
      ``ADMIN_MARKET_CHART_MAX_POINTS`` điểm.
    """
    code = (symbol or "").strip().upper()
    if not code:
        raise AdminActionError(404, "Không tìm thấy cổ phiếu.")
    stock = db.scalar(select(Stock).where(Stock.symbol == code))
    if stock is None:
        raise AdminActionError(404, "Không tìm thấy cổ phiếu.")

    current = now or utcnow_naive()
    today = current.date()
    end_date = to_date or today
    start_date = from_date or (end_date - timedelta(days=DEFAULT_RANGE_DAYS - 1))
    if start_date > end_date:
        raise AdminActionError(
            422, "Khoảng thời gian không hợp lệ (from_date phải trước hoặc bằng to_date)."
        )
    limit_days = max_range_days()
    span_days = (end_date - start_date).days + 1
    if span_days > limit_days:
        raise AdminActionError(
            422, f"Khoảng thời gian tối đa {limit_days} ngày (đang yêu cầu {span_days} ngày)."
        )

    safe_page = max(1, int(page or 1))
    safe_size = max(1, min(200, int(page_size or 50)))

    rows = db.execute(
        select(
            StockPrice.trading_date,
            StockPrice.open_price,
            StockPrice.high_price,
            StockPrice.low_price,
            StockPrice.close_price,
            StockPrice.adjusted_close,
            StockPrice.volume,
            StockPrice.value_traded,
        )
        .where(
            StockPrice.stock_id == stock.id,
            StockPrice.trading_date >= start_date,
            StockPrice.trading_date <= end_date,
        )
        .order_by(StockPrice.trading_date.asc())
    ).all()

    points: list[dict[str, Any]] = []
    missing_ohlc = 0
    zero_volume = 0
    invalid_rows = 0
    for row in rows:
        open_price = _to_float(row.open_price)
        high_price = _to_float(row.high_price)
        low_price = _to_float(row.low_price)
        close_price = _to_float(row.close_price)
        volume = _to_int(row.volume)
        if open_price is None or high_price is None or low_price is None:
            missing_ohlc += 1
        if volume == 0:
            zero_volume += 1
        if _is_invalid_price(open_price, high_price, low_price, close_price):
            invalid_rows += 1
        points.append(
            {
                "trading_date": iso_date(row.trading_date),
                "open_price": open_price,
                "high_price": high_price,
                "low_price": low_price,
                "close_price": close_price,
                "adjusted_close": _to_float(row.adjusted_close),
                "volume": volume,
                "value_traded": _to_float(row.value_traded),
            }
        )

    # Kiểm tra trùng ngày / bất thường / khoảng trống giữa các phiên.
    seen_dates: dict[str, int] = {}
    for point in points:
        key = str(point["trading_date"])
        seen_dates[key] = seen_dates.get(key, 0) + 1
    duplicate_groups = sum(1 for count in seen_dates.values() if count > 1)

    abnormal_days: list[dict[str, Any]] = []
    max_change: float | None = None
    max_gap_days = 0
    previous_close: float | None = None
    previous_date: date | None = None
    for point in points:
        close_price = point["close_price"]
        current_date = normalize_date(point["trading_date"])
        if previous_date is not None and current_date is not None:
            gap = (current_date - previous_date).days
            if gap > max_gap_days:
                max_gap_days = gap
        if (
            previous_close is not None
            and previous_close > 0
            and close_price is not None
        ):
            change = (float(close_price) - previous_close) / previous_close * 100.0
            if max_change is None or abs(change) > abs(max_change):
                max_change = change
            if abs(change) >= ABNORMAL_CHANGE_PERCENT:
                abnormal_days.append(
                    {
                        "trading_date": point["trading_date"],
                        "change_percent": round(change, 2),
                        "close_price": close_price,
                        "previous_close": previous_close,
                    }
                )
        previous_close = float(close_price) if close_price is not None else None
        previous_date = current_date

    bounds = db.execute(
        select(
            func.min(StockPrice.trading_date), func.max(StockPrice.trading_date)
        ).where(StockPrice.stock_id == stock.id)
    ).one()

    total = len(points)
    descending = list(reversed(points))
    offset = (safe_page - 1) * safe_size
    page_items = descending[offset : offset + safe_size]

    chart_points = [
        {
            "date": point["trading_date"],
            "close": point["close_price"],
            "high": point["high_price"],
            "low": point["low_price"],
            "volume": point["volume"],
        }
        for point in points
    ]

    return {
        "symbol": stock.symbol,
        "name": stock.name,
        "exchange": stock.exchange,
        "status": stock.status,
        "price_unit": PRICE_UNIT,
        "from_date": start_date.isoformat(),
        "to_date": end_date.isoformat(),
        "range_days": span_days,
        "max_range_days": limit_days,
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": total_pages(total, safe_size),
        "first_trading_date": iso_date(bounds[0]),
        "latest_trading_date": iso_date(bounds[1]),
        "range_first_date": points[0]["trading_date"] if points else None,
        "range_latest_date": points[-1]["trading_date"] if points else None,
        "stats": {
            "records_in_range": total,
            "missing_ohlc": missing_ohlc,
            "zero_volume": zero_volume,
            "invalid_rows": invalid_rows,
            "duplicate_date_groups": duplicate_groups,
            "abnormal_days_count": len(abnormal_days),
            "max_daily_change_percent": (
                round(max_change, 2) if max_change is not None else None
            ),
            "max_gap_days": max_gap_days,
            "abnormal_threshold_percent": ABNORMAL_CHANGE_PERCENT,
        },
        "abnormal_days": abnormal_days[-ABNORMAL_LIST_LIMIT:],
        "chart": _downsample(chart_points, chart_max_points()),
        "chart_points_total": len(chart_points),
        "items": page_items,
        "read_only": True,
    }


__all__ = [
    "ABNORMAL_CHANGE_PERCENT",
    "DEFAULT_RANGE_DAYS",
    "PRICE_UNIT",
    "get_admin_market_history",
    "get_admin_market_overview",
    "list_admin_market_symbols",
    "max_range_days",
]
