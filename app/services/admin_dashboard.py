"""Số liệu dashboard quản trị (ADMIN01).

Nguyên tắc:
- **Chỉ đọc** (SELECT / COUNT) — không ghi, không sửa schema, không đổi dữ liệu.
- **Không lộ secret**: không trả DSN/mật khẩu/token; lỗi bảng phụ (ví dụ ``news``
  chưa tồn tại ở DB tối giản) quy về ``None`` thay vì làm hỏng cả dashboard.
- **Nhẹ cho VPS 2GB**: các phép đếm bảng lớn (``stock_prices``, ``news``) được
  cache in-process theo TTL ngắn (``ADMIN_DASHBOARD_COUNT_TTL_SECONDS``); phần
  còn lại là truy vấn bảng nhỏ hoặc có index.
- Thời gian DB lưu dạng UTC naive (giống ``sync_status.utcnow_naive``) ⇒ API trả
  ISO 8601 kèm hậu tố ``Z`` để client hiển thị đúng giờ địa phương.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import desc, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.cache import build_cache_key, get_cache
from app.core.config import get_settings
from app.models.models import Stock, StockPrice, SyncLog, User

logger = logging.getLogger(__name__)

#: Khoảng ngày mặc định / tối thiểu / tối đa cho biểu đồ đăng ký tài khoản.
REGISTRATION_DAYS_DEFAULT = 30
REGISTRATION_DAYS_MIN = 7
REGISTRATION_DAYS_MAX = 90
#: Số dòng lịch sử đồng bộ trả về cho dashboard.
SYNC_HISTORY_LIMIT = 10
#: Độ dài tối đa của ``error_message`` (tránh payload phình to bởi traceback dài).
SYNC_ERROR_MAX_CHARS = 300


def utcnow_naive() -> datetime:
    """UTC hiện tại dạng naive — cùng quy ước với cột DATETIME trong DB."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def normalize_date(value: Any) -> date | None:
    """Chuyển giá trị cột DATE/DATETIME (datetime/date/str) về ``date``."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def iso_datetime(value: Any) -> str | None:
    """ISO 8601 UTC (``...Z``) cho cột DATETIME; ``None`` nếu không có giá trị."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return value.isoformat() + "Z"
    raw = str(value).strip()
    if not raw:
        return None
    normalized = raw.replace(" ", "T")
    if normalized.endswith("Z") or "+" in normalized[10:]:
        return normalized
    return normalized + "Z"


def iso_date(value: Any) -> str | None:
    """Chuỗi ``YYYY-MM-DD`` cho cột DATE; ``None`` nếu không có giá trị."""
    parsed = normalize_date(value)
    return parsed.isoformat() if parsed is not None else None


def build_registration_series(
    created_dates: Iterable[date | None],
    *,
    days: int,
    end_date: date,
) -> list[dict[str, Any]]:
    """Chuỗi ngày liên tục (kể cả ngày 0 đăng ký) cho biểu đồ đăng ký."""
    safe_days = max(1, int(days))
    start = end_date - timedelta(days=safe_days - 1)
    counts: dict[date, int] = {}
    for value in created_dates:
        if value is None or value < start or value > end_date:
            continue
        counts[value] = counts.get(value, 0) + 1

    series: list[dict[str, Any]] = []
    for offset in range(safe_days):
        current = start + timedelta(days=offset)
        series.append({"date": current.isoformat(), "count": counts.get(current, 0)})
    return series


def serialize_sync_log(row: SyncLog) -> dict[str, Any]:
    """Rút gọn 1 dòng ``sync_logs`` cho dashboard (cắt ``error_message``)."""
    error = row.error_message
    if error and len(error) > SYNC_ERROR_MAX_CHARS:
        error = error[:SYNC_ERROR_MAX_CHARS] + "…"
    return {
        "id": int(row.id),
        "task_name": row.task_name,
        "symbol": row.symbol,
        "started_at": iso_datetime(row.started_at),
        "finished_at": iso_datetime(row.finished_at),
        "status": row.status,
        "records_affected": int(row.records_affected or 0),
        "error_message": error,
    }


def _safe_scalar(db: Session, sql: str) -> int | None:
    """COUNT an toàn: bảng thiếu/lỗi ⇒ ``None`` (không làm hỏng dashboard)."""
    try:
        value = db.execute(text(sql)).scalar()
    except SQLAlchemyError:
        db.rollback()
        return None
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return None


def _cached_table_counts(db: Session) -> dict[str, int | None]:
    """Đếm bảng lớn (``stock_prices``, ``news``) + cache in-process TTL ngắn."""

    def compute() -> dict[str, int | None]:
        return {
            "price_records": _safe_scalar(db, "SELECT COUNT(*) FROM stock_prices"),
            "price_stocks": _safe_scalar(
                db, "SELECT COUNT(DISTINCT stock_id) FROM stock_prices"
            ),
            "news_total": _safe_scalar(db, "SELECT COUNT(*) FROM news"),
        }

    settings = get_settings()
    ttl = int(getattr(settings, "ADMIN_DASHBOARD_COUNT_TTL_SECONDS", 0) or 0)
    if ttl <= 0:
        return compute()

    key = build_cache_key("admin", scope="dashboard_table_counts")
    try:
        lookup = get_cache().get_or_set(key, compute, ttl=ttl)
        value = lookup.value
        if isinstance(value, dict):
            return dict(value)
        return compute()
    except Exception:  # noqa: BLE001 — cache lỗi không được làm hỏng dashboard
        logger.warning("Không đọc được cache đếm bảng cho dashboard admin")
        return compute()


def collect_admin_dashboard(
    db: Session,
    *,
    days: int = REGISTRATION_DAYS_DEFAULT,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Thu thập toàn bộ số liệu dashboard quản trị từ dữ liệu thật."""
    safe_days = max(REGISTRATION_DAYS_MIN, min(REGISTRATION_DAYS_MAX, int(days)))
    current = now or utcnow_naive()
    today = current.date()
    range_start = today - timedelta(days=safe_days - 1)
    range_cutoff = datetime.combine(range_start, datetime.min.time())
    cutoff_24h = current - timedelta(hours=24)

    # ---------------------------------------------------------------- users
    users_total = int(db.scalar(select(func.count(User.id))) or 0)
    users_active = int(
        db.scalar(select(func.count(User.id)).where(User.is_active.is_(True))) or 0
    )
    users_admins = int(
        db.scalar(select(func.count(User.id)).where(User.role == "admin")) or 0
    )

    created_rows = db.scalars(
        select(User.created_at).where(User.created_at >= range_cutoff)
    ).all()
    registration_series = build_registration_series(
        (normalize_date(value) for value in created_rows),
        days=safe_days,
        end_date=today,
    )
    registered_in_range = sum(item["count"] for item in registration_series)

    # --------------------------------------------------------------- stocks
    stocks_total = int(db.scalar(select(func.count(Stock.id))) or 0)
    stocks_active = int(
        db.scalar(select(func.count(Stock.id)).where(Stock.status == "active")) or 0
    )
    latest_trading_date = iso_date(db.scalar(select(func.max(StockPrice.trading_date))))

    # ------------------------------------- bảng lớn (cache TTL ngắn) + alerts
    table_counts = _cached_table_counts(db)
    alerts_total = _safe_scalar(db, "SELECT COUNT(*) FROM price_alerts")
    alerts_enabled = _safe_scalar(
        db, "SELECT COUNT(*) FROM price_alerts WHERE is_enabled = 1"
    )
    alerts_triggered = _safe_scalar(
        db, "SELECT COUNT(*) FROM price_alerts WHERE is_triggered = 1"
    )

    # ----------------------------------------------------------------- sync
    last_success = (
        db.execute(
            select(SyncLog)
            .where(SyncLog.status == "success", SyncLog.finished_at.is_not(None))
            .order_by(desc(SyncLog.finished_at), desc(SyncLog.id))
            .limit(1)
        )
        .scalars()
        .first()
    )
    last_run = db.scalars(select(SyncLog).order_by(desc(SyncLog.id)).limit(1)).first()
    history_rows = list(
        db.scalars(
            select(SyncLog).order_by(desc(SyncLog.id)).limit(SYNC_HISTORY_LIMIT)
        ).all()
    )
    success_24h = int(
        db.scalar(
            select(func.count(SyncLog.id)).where(
                SyncLog.started_at >= cutoff_24h, SyncLog.status == "success"
            )
        )
        or 0
    )
    failed_24h = int(
        db.scalar(
            select(func.count(SyncLog.id)).where(
                SyncLog.started_at >= cutoff_24h, SyncLog.status == "failed"
            )
        )
        or 0
    )
    running_count = int(
        db.scalar(
            select(func.count(SyncLog.id)).where(SyncLog.status == "running")
        )
        or 0
    )

    # --------------------------------------------------------------- system
    database_state = "connected"
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        db.rollback()
        database_state = "unavailable"

    return {
        "generated_at": current.isoformat() + "Z",
        "users": {
            "total": users_total,
            "active": users_active,
            "inactive": max(users_total - users_active, 0),
            "admins": users_admins,
            "registered_in_range": registered_in_range,
        },
        "registrations": {
            "days": safe_days,
            "range_start": range_start.isoformat(),
            "range_end": today.isoformat(),
            "total": registered_in_range,
            "series": registration_series,
        },
        "stocks": {
            "total": stocks_total,
            "active": stocks_active,
            "latest_trading_date": latest_trading_date,
        },
        "prices": {
            "records": table_counts.get("price_records"),
            "stocks_with_prices": table_counts.get("price_stocks"),
            "latest_trading_date": latest_trading_date,
        },
        "news": {"total": table_counts.get("news_total")},
        "price_alerts": {
            "total": alerts_total,
            "enabled": alerts_enabled,
            "triggered": alerts_triggered,
        },
        "sync": {
            "last_success": (
                {
                    "task_name": last_success.task_name,
                    "finished_at": iso_datetime(last_success.finished_at),
                    "records_affected": int(last_success.records_affected or 0),
                }
                if last_success is not None
                else None
            ),
            "last_run": serialize_sync_log(last_run) if last_run is not None else None,
            "running": running_count,
            "success_24h": success_24h,
            "failed_24h": failed_24h,
            "history": [serialize_sync_log(row) for row in history_rows],
        },
        "system": {"api": "ok", "database": database_state},
    }


__all__ = [
    "REGISTRATION_DAYS_DEFAULT",
    "REGISTRATION_DAYS_MAX",
    "REGISTRATION_DAYS_MIN",
    "SYNC_ERROR_MAX_CHARS",
    "SYNC_HISTORY_LIMIT",
    "build_registration_series",
    "collect_admin_dashboard",
    "iso_date",
    "iso_datetime",
    "normalize_date",
    "serialize_sync_log",
    "utcnow_naive",
]
