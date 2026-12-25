"""Nghiệp vụ API dành riêng cho StockMateCollector (ADMIN05A / TASK 02).

Bao gồm: heartbeat, cấu hình, hàng đợi công việc có lease, nhận tin tức, nhận
giá cổ phiếu và ghi nhận kết quả đồng bộ. Mọi SQL đều tương thích MariaDB
10.1.48 (không CTE/window/JSON, không cột ``TIMESTAMP`` nhiều default).

Nguyên tắc bảo mật:

- Không có endpoint nào nhận câu lệnh SQL/shell; dữ liệu đầu vào được validate
  bằng Pydantic (``app.schemas.collector``) với ``extra="forbid"``.
- Collector không bao giờ ghi trực tiếp DB; mọi thay đổi đi qua service này.
- Thông báo (push) **không** do collector quyết định: tin mới được xếp hàng
  ``news_notify_queue`` trong cùng transaction; lớp notify chạy tại API chính.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import math
import os
import secrets
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.market_calendar import MarketCalendar
from app.schemas.collector import (
    CompanyProfileBatchRequest,
    FinancialIndicatorBatchRequest,
    HeartbeatRequest,
    JobProgressRequest,
    JobResultRequest,
    NewsBatchRequest,
    PriceBatchRequest,
    StockEventBatchRequest,
)
from app.services.collector_auth import CollectorContext
from app.services.news_ingest import (
    CAFEF_NEWS_TYPE_SLUGS,
    fit_symbol_list,
    ingest_news_item,
    ingest_news_item_with_retry,
    make_url_hash,
    merge_symbol_lists,
    normalize_url,
    resolve_category_map,
)
from app.services.news_notify_queue import queue_stats

logger = logging.getLogger(__name__)

JOB_STATUS_QUEUED = "queued"
JOB_STATUS_LEASED = "leased"
JOB_STATUS_DONE = "done"
JOB_STATUS_PARTIAL = "partial"
JOB_STATUS_PENDING = "pending_delivery"
JOB_STATUS_FAILED = "failed"
JOB_STATUS_CANCELLED = "cancelled"

#: Trạng thái kết thúc (không cho claim lại).
TERMINAL_JOB_STATUSES = (
    JOB_STATUS_DONE,
    JOB_STATUS_PARTIAL,
    JOB_STATUS_PENDING,
    JOB_STATUS_FAILED,
    JOB_STATUS_CANCELLED,
)

JOB_TYPE_NEWS = "news"
JOB_TYPE_PRICES = "prices"
JOB_TYPE_COMPANY_PROFILE = "company_profile"
JOB_TYPE_EVENTS = "events"
JOB_TYPE_FINANCIAL = "financial_indicators"
SUPPORTED_JOB_TYPES = (
    JOB_TYPE_NEWS,
    JOB_TYPE_PRICES,
    JOB_TYPE_COMPANY_PROFILE,
    JOB_TYPE_EVENTS,
    JOB_TYPE_FINANCIAL,
)

#: Giá trị hợp lệ cho ``collector_jobs.status``.
JOB_STATUS_VALUES = (
    JOB_STATUS_QUEUED,
    JOB_STATUS_LEASED,
    JOB_STATUS_DONE,
    JOB_STATUS_PARTIAL,
    JOB_STATUS_PENDING,
    JOB_STATUS_FAILED,
    JOB_STATUS_CANCELLED,
)

#: Múi giờ Việt Nam dùng cho khung giờ phiên / ngày giao dịch.
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

_DEFAULT_CATEGORY_SLUG = "tat-ca"
_MAX_ERROR_ITEMS = 20
#: Giới hạn giá trị giá (VNĐ) hợp lệ cho cổ phiếu niêm yết Việt Nam.
_MAX_PRICE_VND = 10_000_000.0
_MAX_CHANGE_PERCENT = 100.0
_DEFAULT_LOGO_BASE_URL = "https://cafefnew.mediacdn.vn/LOGO/"


class CollectorServiceError(Exception):
    """Lỗi nghiệp vụ collector — ``status_code`` dùng để map sang HTTP."""

    def __init__(self, message: str, *, status_code: int = 400, code: str = "error") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _to_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _is_sqlite(db: Session) -> bool:
    try:
        return db.get_bind().dialect.name == "sqlite"
    except Exception:  # noqa: BLE001
        return False


def _news_schema_flags(db: Session) -> dict[str, bool]:
    """Cột/bảng tuỳ chọn của schema ``news`` (tương thích bản cũ & SQLite)."""
    columns: set[str] = set()
    try:
        if _is_sqlite(db):
            rows = db.execute(text("PRAGMA table_info(news)")).all()
            columns = {str(row[1]) for row in rows}
        else:
            rows = db.execute(text("SHOW COLUMNS FROM news")).all()
            columns = {str(row[0]) for row in rows}
    except SQLAlchemyError:
        columns = set()

    tables: set[str] = set()
    try:
        if _is_sqlite(db):
            rows = db.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).all()
            tables = {str(row[0]) for row in rows}
        else:
            rows = db.execute(text("SHOW TABLES")).all()
            tables = {str(row[0]) for row in rows}
    except SQLAlchemyError:
        tables = set()

    return {
        "has_hash": "source_url_hash" in columns,
        "has_attachments": "news_attachments" in tables,
        "has_notify_queue": "news_notify_queue" in tables,
    }


def _active_symbols_all(db: Session) -> list[str]:
    try:
        rows = db.execute(
            text(
                "SELECT symbol FROM stocks WHERE symbol IS NOT NULL "
                "ORDER BY id ASC"
            )
        ).all()
    except SQLAlchemyError:
        return []
    symbols: list[str] = []
    for row in rows:
        value = str(row[0] or "").strip().upper()
        if value and value not in symbols:
            symbols.append(value)
    return symbols


def _watchlist_symbols(db: Session, limit: int) -> list[str]:
    symbols: list[str] = []
    try:
        rows = db.execute(
            text(
                "SELECT DISTINCT s.symbol AS symbol FROM watchlists w "
                "INNER JOIN stocks s ON s.id = w.stock_id "
                "WHERE s.symbol IS NOT NULL ORDER BY s.symbol ASC LIMIT :limit"
            ),
            {"limit": int(limit)},
        ).all()
        for row in rows:
            value = str(row[0] or "").strip().upper()
            if value and value not in symbols:
                symbols.append(value)
    except SQLAlchemyError:
        return []
    return symbols


def _news_symbols_for_config(db: Session) -> list[str]:
    settings = get_settings()
    limit = settings.COLLECTOR_NEWS_MAX_SYMBOLS
    if settings.COLLECTOR_NEWS_SYMBOL_SOURCE == "all":
        return _active_symbols_all(db)[:limit]
    watchlist = _watchlist_symbols(db, limit)
    if watchlist:
        return watchlist
    return _active_symbols_all(db)[: min(limit, 10)]


# ---------------------------------------------------- Lịch tác vụ (ADMIN05B)
def default_task_schedules() -> dict[str, dict[str, Any]]:
    """Lịch mặc định từng tác vụ (ưu tiên + chu kỳ khác nhau, tránh dồn cùng lúc)."""
    settings = get_settings()
    return {
        JOB_TYPE_PRICES: {
            "task_name": JOB_TYPE_PRICES,
            "enabled": bool(settings.COLLECTOR_PRICES_JOB_ENABLED),
            "interval_minutes": int(settings.COLLECTOR_PRICES_INTERVAL_MINUTES),
            "priority": 10,
            "window_start": None,
            "window_end": None,
            "business_days_only": False,
            "symbol_limit": int(settings.COLLECTOR_PRICES_SYMBOLS_PER_JOB),
            "batch_size": int(settings.COLLECTOR_MAX_PRICE_ITEMS),
        },
        JOB_TYPE_NEWS: {
            "task_name": JOB_TYPE_NEWS,
            "enabled": bool(settings.COLLECTOR_NEWS_JOB_ENABLED),
            "interval_minutes": int(settings.COLLECTOR_NEWS_INTERVAL_MINUTES),
            "priority": 20,
            "window_start": None,
            "window_end": None,
            "business_days_only": False,
            "symbol_limit": int(settings.COLLECTOR_NEWS_MAX_SYMBOLS),
            "batch_size": int(settings.COLLECTOR_MAX_NEWS_ITEMS),
        },
        JOB_TYPE_EVENTS: {
            "task_name": JOB_TYPE_EVENTS,
            "enabled": bool(settings.COLLECTOR_EVENTS_JOB_ENABLED),
            "interval_minutes": int(settings.COLLECTOR_EVENTS_INTERVAL_MINUTES),
            "priority": 40,
            "window_start": None,
            "window_end": None,
            "business_days_only": False,
            "symbol_limit": int(settings.COLLECTOR_EVENTS_SYMBOLS_PER_JOB),
            "batch_size": int(settings.COLLECTOR_MAX_EVENT_ITEMS),
        },
        JOB_TYPE_COMPANY_PROFILE: {
            "task_name": JOB_TYPE_COMPANY_PROFILE,
            "enabled": bool(settings.COLLECTOR_COMPANY_PROFILE_JOB_ENABLED),
            "interval_minutes": int(settings.COLLECTOR_COMPANY_PROFILE_INTERVAL_MINUTES),
            "priority": 50,
            "window_start": None,
            "window_end": None,
            "business_days_only": False,
            "symbol_limit": int(settings.COLLECTOR_PROFILE_SYMBOLS_PER_JOB),
            "batch_size": int(settings.COLLECTOR_MAX_PROFILE_ITEMS),
        },
        JOB_TYPE_FINANCIAL: {
            "task_name": JOB_TYPE_FINANCIAL,
            "enabled": bool(settings.COLLECTOR_FINANCIAL_JOB_ENABLED),
            "interval_minutes": int(settings.COLLECTOR_FINANCIAL_INTERVAL_MINUTES),
            "priority": 60,
            "window_start": None,
            "window_end": None,
            "business_days_only": False,
            "symbol_limit": int(settings.COLLECTOR_FINANCIAL_SYMBOLS_PER_JOB),
            "batch_size": int(settings.COLLECTOR_MAX_FINANCIAL_ITEMS),
        },
    }



def _schedule_from_row(row: dict[str, Any], default: dict[str, Any]) -> dict[str, Any]:
    merged = dict(default)
    if not row:
        return merged
    merged.update(
        {
            "enabled": bool(int(row.get("enabled") or 0)),
            "interval_minutes": int(row.get("interval_minutes") or 0),
            "priority": int(row.get("priority") or default["priority"]),
            "window_start": row.get("window_start") or None,
            "window_end": row.get("window_end") or None,
            "business_days_only": bool(int(row.get("business_days_only") or 0)),
            "symbol_limit": (
                int(row["symbol_limit"])
                if row.get("symbol_limit") is not None
                else default["symbol_limit"]
            ),
            "batch_size": (
                int(row["batch_size"])
                if row.get("batch_size") is not None
                else default["batch_size"]
            ),
        }
    )
    return merged


def get_task_schedules(db: Session) -> dict[str, dict[str, Any]]:
    """Lịch tác vụ hiện hành = mặc định (settings) ghi đè bởi bảng cấu hình."""
    defaults = default_task_schedules()
    try:
        rows = (
            db.execute(
                text(
                    "SELECT task_name, enabled, interval_minutes, priority, "
                    "window_start, window_end, business_days_only, symbol_limit, "
                    "batch_size FROM collector_task_schedules"
                )
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        rows = []
    stored = {str(row["task_name"]): dict(row) for row in rows}
    return {
        name: _schedule_from_row(stored.get(name) or {}, default)
        for name, default in defaults.items()
    }


def _parse_hhmm(value: str | None) -> time | None:
    raw = str(value or "").strip()
    if not raw or ":" not in raw:
        return None
    try:
        hour, minute = raw.split(":", 1)
        return time(int(hour), int(minute))
    except (TypeError, ValueError):
        return None


def _vn_datetime(now: datetime) -> datetime:
    """UTC-naive (như cột DB) → giờ Việt Nam (có timezone)."""
    return (now.replace(tzinfo=timezone.utc)).astimezone(VN_TZ)


def is_schedule_active(
    schedule: dict[str, Any],
    *,
    now: datetime,
    calendar: MarketCalendar | None = None,
) -> bool:
    """Có nằm trong khung giờ/ngày cho phép của tác vụ không."""
    current = _vn_datetime(now)
    if schedule.get("business_days_only"):
        cal = calendar or MarketCalendar.from_settings()
        if not cal.is_trading_day(current.date()):
            return False
    start = _parse_hhmm(schedule.get("window_start"))
    end = _parse_hhmm(schedule.get("window_end"))
    if start is None or end is None:
        return True
    current_time = current.time()
    if start <= end:
        return start <= current_time <= end
    # Khung giờ qua nửa đêm (ví dụ 22:00 → 02:00).
    return current_time >= start or current_time <= end


def upsert_task_schedule(
    db: Session,
    *,
    task_name: str,
    enabled: bool,
    interval_minutes: int,
    priority: int,
    window_start: str | None,
    window_end: str | None,
    business_days_only: bool,
    symbol_limit: int | None,
    batch_size: int | None,
    updated_by: str | None,
    now: datetime | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    exists = db.execute(
        text(
            "SELECT task_name FROM collector_task_schedules WHERE task_name = :name"
        ),
        {"name": task_name},
    ).first()
    params = {
        "name": task_name,
        "enabled": 1 if enabled else 0,
        "interval": int(interval_minutes),
        "priority": int(priority),
        "window_start": window_start,
        "window_end": window_end,
        "business": 1 if business_days_only else 0,
        "symbol_limit": symbol_limit,
        "batch_size": batch_size,
        "now": stamp,
        "by": (updated_by or "")[:50] or None,
    }
    if exists is None:
        db.execute(
            text(
                "INSERT INTO collector_task_schedules (task_name, enabled, "
                "interval_minutes, priority, window_start, window_end, "
                "business_days_only, symbol_limit, batch_size, updated_at, "
                "updated_by) VALUES (:name, :enabled, :interval, :priority, "
                ":window_start, :window_end, :business, :symbol_limit, "
                ":batch_size, :now, :by)"
            ),
            params,
        )
    else:
        db.execute(
            text(
                "UPDATE collector_task_schedules SET enabled = :enabled, "
                "interval_minutes = :interval, priority = :priority, "
                "window_start = :window_start, window_end = :window_end, "
                "business_days_only = :business, symbol_limit = :symbol_limit, "
                "batch_size = :batch_size, updated_at = :now, updated_by = :by "
                "WHERE task_name = :name"
            ),
            params,
        )
    if commit:
        db.commit()
    return get_task_schedules(db)[task_name]



def build_collector_config(db: Session) -> dict[str, Any]:
    """Cấu hình collector cần (không chứa secret/DB credential/push token)."""
    settings = get_settings()
    news_symbols = _news_symbols_for_config(db)
    total_stocks = len(_active_symbols_all(db))
    schedules = get_task_schedules(db)
    config: dict[str, Any] = {
        "feature": "stockmate-collector",
        "news": {
            "enabled": bool(settings.COLLECTOR_NEWS_JOB_ENABLED),
            "interval_minutes": settings.COLLECTOR_NEWS_INTERVAL_MINUTES,
            "pages": settings.COLLECTOR_NEWS_PAGES,
            "page_size": settings.COLLECTOR_NEWS_PAGE_SIZE,
            "max_items_per_job": settings.COLLECTOR_NEWS_MAX_ITEMS_PER_JOB,
            "max_symbols": settings.COLLECTOR_NEWS_MAX_SYMBOLS,
            "symbol_source": settings.COLLECTOR_NEWS_SYMBOL_SOURCE,
            "symbols": news_symbols,
        },
        "prices": {
            "enabled": bool(settings.COLLECTOR_PRICES_JOB_ENABLED),
            "interval_minutes": settings.COLLECTOR_PRICES_INTERVAL_MINUTES,
            "symbols_per_job": settings.COLLECTOR_PRICES_SYMBOLS_PER_JOB,
            "total_symbols": total_stocks,
        },
        "company_profile": {
            "enabled": bool(settings.COLLECTOR_COMPANY_PROFILE_JOB_ENABLED),
            "interval_minutes": settings.COLLECTOR_COMPANY_PROFILE_INTERVAL_MINUTES,
            "symbols_per_job": settings.COLLECTOR_PROFILE_SYMBOLS_PER_JOB,
        },
        "events": {
            "enabled": bool(settings.COLLECTOR_EVENTS_JOB_ENABLED),
            "interval_minutes": settings.COLLECTOR_EVENTS_INTERVAL_MINUTES,
            "symbols_per_job": settings.COLLECTOR_EVENTS_SYMBOLS_PER_JOB,
        },
        "financial_indicators": {
            "enabled": bool(settings.COLLECTOR_FINANCIAL_JOB_ENABLED),
            "interval_minutes": settings.COLLECTOR_FINANCIAL_INTERVAL_MINUTES,
            "symbols_per_job": settings.COLLECTOR_FINANCIAL_SYMBOLS_PER_JOB,
        },
        "tasks": [
            {
                "task_name": name,
                "enabled": bool(item["enabled"]),
                "interval_minutes": int(item["interval_minutes"]),
                "priority": int(item["priority"]),
                "window_start": item.get("window_start"),
                "window_end": item.get("window_end"),
                "business_days_only": bool(item.get("business_days_only")),
                "symbol_limit": item.get("symbol_limit"),
                "batch_size": item.get("batch_size"),
            }
            for name, item in schedules.items()
        ],
        "limits": {
            "max_news_items_per_request": settings.COLLECTOR_MAX_NEWS_ITEMS,
            "max_price_items_per_request": settings.COLLECTOR_MAX_PRICE_ITEMS,
            "max_profile_items_per_request": settings.COLLECTOR_MAX_PROFILE_ITEMS,
            "max_event_items_per_request": settings.COLLECTOR_MAX_EVENT_ITEMS,
            "max_financial_items_per_request": settings.COLLECTOR_MAX_FINANCIAL_ITEMS,
            "max_body_bytes": settings.COLLECTOR_MAX_BODY_BYTES,
        },
        "job_lease_seconds": settings.COLLECTOR_JOB_LEASE_SECONDS,
        "heartbeat_interval_seconds": 60,
        "server_time": utcnow_naive().isoformat(),
    }
    fingerprint_source = {k: v for k, v in config.items() if k != "server_time"}
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_source, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]
    config["config_version"] = fingerprint
    return config


def record_heartbeat(
    db: Session, ctx: CollectorContext, payload: HeartbeatRequest
) -> dict[str, Any]:
    """Ghi nhận heartbeat của collector + trả thông tin nhịp kế tiếp."""
    settings = get_settings()
    now = utcnow_naive()
    resources = payload.resources
    db.execute(
        text(
            "INSERT INTO collector_heartbeats (collector_id, collected_at, "
            "queue_pending, queue_bytes, queue_dead, last_error, version, "
            "hostname, uptime_seconds, cpu_percent, memory_percent, "
            "mem_used_bytes, mem_total_bytes, disk_percent, disk_free_bytes, "
            "disk_total_bytes, load_avg_1m) VALUES (:cid, :now, :pending, "
            ":qbytes, :qdead, :last_error, :version, :hostname, :uptime, "
            ":cpu, :mem_pct, :mem_used, :mem_total, :disk_pct, :disk_free, "
            ":disk_total, :load1)"
        ),
        {
            "cid": ctx.collector_id,
            "now": now,
            "pending": payload.queue.pending,
            "qbytes": payload.queue.bytes,
            "qdead": payload.queue.dead,
            "last_error": payload.last_error,
            "version": payload.collector_version,
            "hostname": payload.hostname,
            "uptime": payload.uptime_seconds,
            "cpu": resources.cpu_percent if resources else None,
            "mem_pct": resources.memory_percent if resources else None,
            "mem_used": resources.mem_used_bytes if resources else None,
            "mem_total": resources.mem_total_bytes if resources else None,
            "disk_pct": resources.disk_percent if resources else None,
            "disk_free": resources.disk_free_bytes if resources else None,
            "disk_total": resources.disk_total_bytes if resources else None,
            "load1": resources.load_avg_1m if resources else None,
        },
    )
    cutoff = now - timedelta(days=settings.COLLECTOR_HEARTBEAT_RETENTION_DAYS)
    db.execute(
        text("DELETE FROM collector_heartbeats WHERE collected_at < :cutoff"),
        {"cutoff": cutoff},
    )
    db.commit()
    config = build_collector_config(db)
    return {
        "ok": True,
        "collector_id": ctx.collector_id,
        "server_time": now.isoformat(),
        "heartbeat_interval_seconds": 60,
        "config_version": config["config_version"],
    }


# ----------------------------------------------------------- Hàng đợi công việc
def _news_symbol_candidates(db: Session) -> list[str]:
    """Toàn bộ mã ứng viên cho job tin tức (chưa cắt theo giới hạn/job)."""
    settings = get_settings()
    if settings.COLLECTOR_NEWS_SYMBOL_SOURCE == "all":
        return _active_symbols_all(db)
    watchlist = _watchlist_symbols(db, 500)
    if watchlist:
        return watchlist
    return _active_symbols_all(db)[:10]


def _count_jobs(db: Session, job_type: str) -> int:
    try:
        return int(
            db.execute(
                text("SELECT COUNT(*) FROM collector_jobs WHERE job_type = :jt"),
                {"jt": job_type},
            ).scalar()
            or 0
        )
    except SQLAlchemyError:
        return 0


def _rotated_symbol_payload(
    db: Session,
    job_type: str,
    symbols: list[str],
    chunk_limit: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Chọn chunk mã luân phiên theo số job đã tạo ⇒ phủ hết mã, không bỏ sót."""
    total = len(symbols)
    if total <= 0:
        return None
    chunk = max(1, min(int(chunk_limit or total), total))
    jobs_created = _count_jobs(db, job_type)
    offset = (jobs_created * chunk) % total
    rotated = symbols[offset:] + symbols[:offset]
    payload: dict[str, Any] = {
        "symbols": rotated[:chunk],
        "chunk_index": jobs_created,
        "total_symbols": total,
    }
    if extra:
        payload.update(extra)
    return payload


def _job_payload_builder(
    db: Session, job_type: str, schedule: dict[str, Any]
) -> dict[str, Any] | None:
    settings = get_settings()
    limit = int(schedule.get("symbol_limit") or 0) or 50
    batch = int(schedule.get("batch_size") or 0) or settings.outbox_batch_size
    if job_type == JOB_TYPE_NEWS:
        extra = {
            "pages": settings.COLLECTOR_NEWS_PAGES,
            "page_size": settings.COLLECTOR_NEWS_PAGE_SIZE,
            "max_items": batch,
        }
        return _rotated_symbol_payload(
            db, job_type, _news_symbol_candidates(db), limit, extra
        )
    symbols = _active_symbols_all(db)
    if job_type in (
        JOB_TYPE_PRICES,
        JOB_TYPE_COMPANY_PROFILE,
        JOB_TYPE_EVENTS,
        JOB_TYPE_FINANCIAL,
    ):
        return _rotated_symbol_payload(db, job_type, symbols, limit)
    return None


def _news_job_payload(db: Session) -> dict[str, Any] | None:
    schedule = get_task_schedules(db)[JOB_TYPE_NEWS]
    return _job_payload_builder(db, JOB_TYPE_NEWS, schedule)


def _price_job_payload(db: Session) -> dict[str, Any] | None:
    schedule = get_task_schedules(db)[JOB_TYPE_PRICES]
    return _job_payload_builder(db, JOB_TYPE_PRICES, schedule)


def recover_interrupted_jobs(db: Session, *, now: datetime | None = None) -> dict[str, int]:
    """Phục hồi job bị gián đoạn: lease quá hạn ⇒ trả về hàng đợi hoặc thất bại."""
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    failed = db.execute(
        text(
            "UPDATE collector_jobs SET status = :failed, finished_at = :now, "
            "updated_at = :now, result = :result, lease_token = NULL, "
            "lease_expires_at = NULL WHERE status = :leased "
            "AND lease_expires_at IS NOT NULL AND lease_expires_at < :now "
            "AND attempts >= max_attempts"
        ),
        {
            "failed": JOB_STATUS_FAILED,
            "leased": JOB_STATUS_LEASED,
            "now": stamp,
            "result": "lease_expired",
        },
    )
    requeued = db.execute(
        text(
            "UPDATE collector_jobs SET status = :queued, collector_id = NULL, "
            "lease_token = NULL, lease_expires_at = NULL, updated_at = :now "
            "WHERE status = :leased AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at < :now AND attempts < max_attempts"
        ),
        {
            "queued": JOB_STATUS_QUEUED,
            "leased": JOB_STATUS_LEASED,
            "now": stamp,
        },
    )
    return {
        "failed": int(failed.rowcount or 0),
        "requeued": int(requeued.rowcount or 0),
    }


def create_job(
    db: Session,
    job_type: str,
    *,
    payload: dict[str, Any] | None = None,
    priority: int | None = None,
    max_attempts: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Tạo 1 job thủ công (Admin bấm 'Đồng bộ ngay') — chưa commit."""
    settings = get_settings()
    if job_type not in SUPPORTED_JOB_TYPES:
        raise CollectorServiceError(
            f"Loại tác vụ không được hỗ trợ: {job_type}",
            status_code=422,
            code="unsupported_job_type",
        )
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    schedule = get_task_schedules(db)[job_type]
    if payload is None:
        payload = _job_payload_builder(db, job_type, schedule)
        if payload is None:
            raise CollectorServiceError(
                "Không có mã cổ phiếu nào để đồng bộ",
                status_code=422,
                code="no_symbols",
            )
    else:
        limit = max(1, int(schedule.get("symbol_limit") or 120))
        if isinstance(payload.get("symbols"), list) and len(payload["symbols"]) > limit:
            payload = {**payload, "symbols": list(payload["symbols"])[:limit]}
    effective_priority = (
        int(priority) if priority is not None else int(schedule.get("priority") or 100)
    )
    attempts = int(max_attempts or settings.COLLECTOR_JOB_MAX_ATTEMPTS)
    result = db.execute(
        text(
            "INSERT INTO collector_jobs (job_type, status, payload, attempts, "
            "max_attempts, priority, created_at, updated_at) VALUES (:jt, "
            ":status, :payload, 0, :max_attempts, :priority, :now, :now)"
        ),
        {
            "jt": job_type,
            "status": JOB_STATUS_QUEUED,
            "payload": json.dumps(payload, ensure_ascii=False),
            "max_attempts": max(1, attempts),
            "priority": effective_priority,
            "now": stamp,
        },
    )
    job_id = int(result.lastrowid) if result.lastrowid else None
    if job_id is None:
        row = db.execute(
            text(
                "SELECT id FROM collector_jobs WHERE job_type = :jt "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"jt": job_type},
        ).first()
        job_id = int(row[0]) if row else None
    return {
        "job_id": job_id,
        "job_type": job_type,
        "status": JOB_STATUS_QUEUED,
        "priority": effective_priority,
        "payload": payload,
    }



def ensure_due_jobs(db: Session, *, now: datetime | None = None) -> int:
    """Tạo job mới theo lịch từng tác vụ; ưu tiên + khung giờ + luân phiên mã.

    ADMIN05C: khi scheduler thống nhất (``sync_hub``) bật, hàm này **không** tự
    tạo job nữa (chỉ phục hồi job gián đoạn) ⇒ không còn 2 scheduler chạy song
    song. Endpoint Collector cũ vẫn hoạt động bình thường (claim/result).
    """
    settings = get_settings()
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    schedules = get_task_schedules(db)
    calendar = MarketCalendar.from_settings()
    created = 0
    # ADMIN05C: scheduler thống nhất (sync_hub) là chủ sở hữu khi bị tắt ở đây;
    # mặc định vẫn cho Collector cũ tự tạo job để giữ tương thích ngược.
    unified_scheduler_active = not bool(settings.SYNC_LEGACY_COLLECTOR_SCHEDULER_ENABLED)
    lock_owner = f"collector-scheduler-{os.getpid()}"[:128]
    lock_acquired = False
    try:
        recover_interrupted_jobs(db, now=stamp)
        if unified_scheduler_active:
            db.commit()
            return 0
        # ADMIN05C: dùng CHUNG khóa scheduler trong DB với scheduler thống nhất
        # ⇒ 2 tiến trình/2 VPS không thể cùng tạo job lịch ở 1 thời điểm.
        from app.services import sync_control
        from app.services.sync_hub import SCHEDULER_LOCK

        if not sync_control.acquire_lock(
            db, SCHEDULER_LOCK, lock_owner, ttl_seconds=30, now=stamp
        ):
            db.rollback()
            return 0
        lock_acquired = True
        ordered = sorted(
            schedules.items(), key=lambda item: (int(item[1]["priority"]), item[0])
        )
        for job_type, schedule in ordered:
            if not schedule.get("enabled") or int(schedule.get("interval_minutes") or 0) <= 0:
                continue
            if not is_schedule_active(schedule, now=stamp, calendar=calendar):
                continue
            active = db.execute(
                text(
                    "SELECT id FROM collector_jobs WHERE job_type = :jt "
                    "AND status IN (:queued, :leased) ORDER BY id ASC LIMIT 1"
                ),
                {
                    "jt": job_type,
                    "queued": JOB_STATUS_QUEUED,
                    "leased": JOB_STATUS_LEASED,
                },
            ).first()
            if active is not None:
                continue
            # ADMIN05C: không tạo job Collector cũ khi job engine đang chạy cùng loại.
            overlap = db.execute(
                text(
                    "SELECT id FROM sync_jobs WHERE job_type = :jt "
                    "AND status IN ('PENDING', 'RUNNING', 'CANCEL_REQUESTED') "
                    "ORDER BY id ASC LIMIT 1"
                ),
                {"jt": job_type},
            ).first()
            if overlap is not None:
                continue
            latest = db.execute(
                text(
                    "SELECT created_at FROM collector_jobs WHERE job_type = :jt "
                    "ORDER BY id DESC LIMIT 1"
                ),
                {"jt": job_type},
            ).first()
            latest_at = _parse_dt(latest[0]) if latest else None
            if latest_at is not None and (
                stamp - latest_at
                < timedelta(minutes=int(schedule.get("interval_minutes") or 0))
            ):
                continue
            payload = _job_payload_builder(db, job_type, schedule)
            if payload is None:
                continue
            db.execute(
                text(
                    "INSERT INTO collector_jobs (job_type, status, payload, attempts, "
                    "max_attempts, priority, created_at, updated_at) VALUES (:jt, "
                    ":status, :payload, 0, :max_attempts, :priority, :now, :now)"
                ),
                {
                    "jt": job_type,
                    "status": JOB_STATUS_QUEUED,
                    "payload": json.dumps(payload, ensure_ascii=False),
                    "max_attempts": settings.COLLECTOR_JOB_MAX_ATTEMPTS,
                    "priority": int(schedule.get("priority") or 100),
                    "now": stamp,
                },
            )
            created += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        if lock_acquired:
            from app.services import sync_control
            from app.services.sync_hub import SCHEDULER_LOCK

            sync_control.release_lock(db, SCHEDULER_LOCK, lock_owner)
    return created


def claim_job(
    db: Session,
    collector_id: str,
    job_types: list[str],
    *,
    lease_seconds: int | None = None,
    now: datetime | None = None,
    auto_create: bool = True,
) -> dict[str, Any] | None:
    """Giành quyền thực thi 1 job còn hạn (lease) — trả ``None`` nếu không có."""
    settings = get_settings()
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    types = [t for t in job_types if t in SUPPORTED_JOB_TYPES]
    if not types:
        return None
    if auto_create:
        ensure_due_jobs(db, now=stamp)

    requested = int(lease_seconds or settings.COLLECTOR_JOB_LEASE_SECONDS)
    effective_lease = max(30, min(requested, settings.COLLECTOR_JOB_LEASE_SECONDS))
    placeholders = ", ".join(f":t{index}" for index in range(len(types)))
    params: dict[str, Any] = {
        "jt_queued": JOB_STATUS_QUEUED,
        "jt_leased": JOB_STATUS_LEASED,
        "now": stamp,
    }
    for index, value in enumerate(types):
        params[f"t{index}"] = value

    for _attempt in range(5):
        candidate = db.execute(
            text(
                "SELECT id FROM collector_jobs "
                f"WHERE job_type IN ({placeholders}) "
                "AND attempts < max_attempts AND cancel_requested = 0 "
                "AND (status = :jt_queued "
                "OR (status = :jt_leased AND lease_expires_at IS NOT NULL "
                "AND lease_expires_at < :now)) "
                "ORDER BY priority ASC, id ASC LIMIT 1"
            ),
            params,
        ).first()
        if candidate is None:
            return None
        job_id = int(candidate[0])
        lease_until = stamp + timedelta(seconds=effective_lease)
        lease_token = secrets.token_hex(16)
        result = db.execute(
            text(
                "UPDATE collector_jobs SET status = :leased, collector_id = :cid, "
                "lease_token = :token, lease_expires_at = :lease, "
                "attempts = attempts + 1, progress_current = 0, "
                "progress_total = 0, progress_message = NULL, "
                "progress_updated_at = :now, started_at = COALESCE(started_at, :now), "
                "updated_at = :now "
                "WHERE id = :id AND attempts < max_attempts AND cancel_requested = 0 "
                "AND (status = :queued "
                "OR (status = :leased AND lease_expires_at IS NOT NULL "
                "AND lease_expires_at < :now))"
            ),
            {
                "leased": JOB_STATUS_LEASED,
                "cid": collector_id,
                "token": lease_token,
                "lease": lease_until,
                "now": stamp,
                "id": job_id,
                "queued": JOB_STATUS_QUEUED,
            },
        )
        if result.rowcount == 1:
            db.commit()
            row = (
                db.execute(
                    text(
                        "SELECT id, job_type, payload, attempts, max_attempts, "
                        "lease_expires_at, started_at, lease_token, priority, "
                        "progress_current, progress_total, progress_message, "
                        "cancel_requested FROM collector_jobs WHERE id = :id"
                    ),
                    {"id": job_id},
                )
                .mappings()
                .first()
            )
            if not row:
                return None
            try:
                payload = json.loads(row["payload"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            return {
                "job_id": int(row["id"]),
                "job_type": row["job_type"],
                "payload": payload,
                "attempts": int(row["attempts"] or 0),
                "max_attempts": int(row["max_attempts"] or 0),
                "priority": int(row["priority"] or 100),
                "lease_token": row["lease_token"],
                "lease_expires_at": _iso(_parse_dt(row["lease_expires_at"])),
                "started_at": _iso(_parse_dt(row["started_at"])),
                "progress": {
                    "current": int(row["progress_current"] or 0),
                    "total": int(row["progress_total"] or 0),
                    "message": row["progress_message"],
                },
                "cancel_requested": bool(int(row["cancel_requested"] or 0)),
            }
        db.rollback()
    return None


def _record_sync_log(
    db: Session,
    *,
    task_name: str,
    status: str,
    records_affected: int,
    error_message: str | None,
    now: datetime,
) -> None:
    """Ghi ``sync_logs`` để trang quản trị/giám sát thấy lượt đồng bộ collector."""
    try:
        db.execute(
            text(
                "INSERT INTO sync_logs (task_name, started_at, finished_at, status, "
                "records_affected, error_message) VALUES (:task, :now, :now, "
                ":status, :records, :err)"
            ),
            {
                "task": task_name[:100],
                "now": now,
                "status": status,
                "records": int(records_affected),
                "err": (error_message or None) and str(error_message)[:400],
            },
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.debug("Không ghi được sync_logs cho collector task=%s", task_name)


def complete_job(
    db: Session,
    collector_id: str,
    job_id: int,
    result: JobResultRequest,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Ghi nhận kết quả đồng bộ của collector cho 1 job đã lease."""
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    row = (
        db.execute(
            text(
                "SELECT id, job_type, status, collector_id, attempts, max_attempts, "
                "lease_expires_at, lease_token, cancel_requested "
                "FROM collector_jobs WHERE id = :id"
            ),
            {"id": int(job_id)},
        )
        .mappings()
        .first()
    )
    if not row:
        raise CollectorServiceError(
            "Job không tồn tại", status_code=404, code="job_not_found"
        )
    current_status = str(row["status"])
    if current_status in TERMINAL_JOB_STATUSES:
        if row["collector_id"] == collector_id:
            # Báo cáo lại do retry mạng ⇒ idempotent, không xử lý hai lần.
            return {
                "ok": True,
                "job_id": int(job_id),
                "status": current_status,
                "already_reported": True,
                "attempts": int(row["attempts"] or 0),
                "will_retry": False,
            }
        raise CollectorServiceError(
            "Job đã được báo cáo bởi collector khác",
            status_code=409,
            code="job_conflict",
        )
    if current_status != JOB_STATUS_LEASED or row["collector_id"] != collector_id:
        raise CollectorServiceError(
            "Job không thuộc quyền collector này",
            status_code=409,
            code="job_not_owned",
        )

    # ADMIN05B: xác thực lease token (phân biệt từng lần claim) + hạn lease.
    expected_token = row["lease_token"]
    supplied_token = (result.lease_token or "").strip()
    if expected_token and not supplied_token:
        raise CollectorServiceError(
            "Thiếu lease_token — không chấp nhận kết quả từ lease cũ",
            status_code=409,
            code="lease_token_required",
        )
    if expected_token and supplied_token != str(expected_token):
        raise CollectorServiceError(
            "lease_token không khớp — kết quả thuộc lease cũ",
            status_code=409,
            code="stale_lease",
        )
    lease_until = _parse_dt(row["lease_expires_at"])
    if lease_until is not None and lease_until < stamp:
        raise CollectorServiceError(
            "Lease đã hết hạn — không chấp nhận kết quả từ lease cũ",
            status_code=409,
            code="lease_expired",
        )

    attempts = int(row["attempts"] or 0)
    max_attempts = int(row["max_attempts"] or 0)
    cancelled_by_admin = bool(int(row["cancel_requested"] or 0))
    effective_status = "cancelled" if cancelled_by_admin else str(result.status)
    message = result.message
    if cancelled_by_admin and not message:
        message = "cancelled_by_admin"
    details = json.dumps(
        {
            "status": effective_status,
            "records_affected": result.records_affected,
            "failed": result.failed,
            "duration_ms": result.duration_ms,
            "message": message,
            "stats": result.stats or {},
            "cancelled_by_admin": cancelled_by_admin,
        },
        ensure_ascii=False,
    )
    will_retry = False
    if effective_status in {"success", "partial", "pending_delivery", "cancelled"}:
        final_status = {
            "success": JOB_STATUS_DONE,
            "partial": JOB_STATUS_PARTIAL,
            "pending_delivery": JOB_STATUS_PENDING,
            "cancelled": JOB_STATUS_CANCELLED,
        }[effective_status]
        db.execute(
            text(
                "UPDATE collector_jobs SET status = :status, finished_at = :now, "
                "updated_at = :now, result = :result, lease_expires_at = NULL, "
                "lease_token = NULL WHERE id = :id"
            ),
            {
                "status": final_status,
                "now": stamp,
                "result": details,
                "id": int(job_id),
            },
        )
    elif attempts < max_attempts:
        final_status = JOB_STATUS_QUEUED
        will_retry = True
        db.execute(
            text(
                "UPDATE collector_jobs SET status = :status, collector_id = NULL, "
                "lease_expires_at = NULL, lease_token = NULL, "
                "updated_at = :now, result = :result WHERE id = :id"
            ),
            {
                "status": final_status,
                "now": stamp,
                "result": details,
                "id": int(job_id),
            },
        )
    else:
        final_status = JOB_STATUS_FAILED
        db.execute(
            text(
                "UPDATE collector_jobs SET status = :status, finished_at = :now, "
                "updated_at = :now, result = :result, lease_expires_at = NULL, "
                "lease_token = NULL WHERE id = :id"
            ),
            {
                "status": final_status,
                "now": stamp,
                "result": details,
                "id": int(job_id),
            },
        )

    db.execute(
        text(
            "INSERT INTO collector_sync_results (job_id, collector_id, job_type, "
            "status, records_affected, failed, duration_ms, message, details, "
            "created_at) VALUES (:job_id, :cid, :jt, :status, :records, :failed, "
            ":duration, :message, :details, :now)"
        ),
        {
            "job_id": int(job_id),
            "cid": collector_id,
            "jt": row["job_type"],
            "status": effective_status,
            "records": result.records_affected,
            "failed": result.failed,
            "duration": result.duration_ms,
            "message": message,
            "details": details,
            "now": stamp,
        },
    )
    db.commit()
    _record_sync_log(
        db,
        task_name=f"collector_{row['job_type']}",
        status=effective_status,
        records_affected=result.records_affected,
        error_message=message if effective_status != "success" else None,
        now=stamp,
    )
    return {
        "ok": True,
        "job_id": int(job_id),
        "status": final_status,
        "already_reported": False,
        "attempts": attempts,
        "will_retry": will_retry,
    }


def update_job_progress(
    db: Session,
    collector_id: str,
    job_id: int,
    payload: JobProgressRequest,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Ghi tiến độ thực của job + trả ``cancel_requested`` để collector dừng an toàn."""
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    row = (
        db.execute(
            text(
                "SELECT id, job_type, status, collector_id, lease_expires_at, "
                "lease_token, cancel_requested FROM collector_jobs WHERE id = :id"
            ),
            {"id": int(job_id)},
        )
        .mappings()
        .first()
    )
    if not row:
        raise CollectorServiceError(
            "Job không tồn tại", status_code=404, code="job_not_found"
        )
    if str(row["status"]) != JOB_STATUS_LEASED or row["collector_id"] != collector_id:
        raise CollectorServiceError(
            "Job không thuộc quyền collector này",
            status_code=409,
            code="job_not_owned",
        )
    expected_token = row["lease_token"]
    supplied_token = (payload.lease_token or "").strip()
    if expected_token and not supplied_token:
        raise CollectorServiceError(
            "Thiếu lease_token", status_code=409, code="lease_token_required"
        )
    if expected_token and supplied_token != str(expected_token):
        raise CollectorServiceError(
            "lease_token không khớp — lease cũ",
            status_code=409,
            code="stale_lease",
        )
    lease_until = _parse_dt(row["lease_expires_at"])
    if lease_until is not None and lease_until < stamp:
        raise CollectorServiceError(
            "Lease đã hết hạn", status_code=409, code="lease_expired"
        )
    db.execute(
        text(
            "UPDATE collector_jobs SET progress_current = :current, "
            "progress_total = :total, progress_message = :message, "
            "progress_updated_at = :now, updated_at = :now WHERE id = :id"
        ),
        {
            "current": int(payload.current),
            "total": int(payload.total),
            "message": (payload.message or payload.stage or "")[:255] or None,
            "now": stamp,
            "id": int(job_id),
        },
    )
    db.commit()
    return {
        "ok": True,
        "job_id": int(job_id),
        "cancel_requested": bool(int(row["cancel_requested"] or 0)),
        "lease_expires_at": _iso(lease_until),
        "progress": {"current": int(payload.current), "total": int(payload.total)},
    }


# --------------------------------------------------------- Nhận dữ liệu tin tức
# --------------------------------------------------------- Nhận dữ liệu tin tức
class _UnknownCategory(Exception):
    pass


def _ingest_news_with_retry(
    db: Session, *, attempts: int = 3, **kwargs: Any
) -> dict[str, Any]:
    """Ghi 1 tin + commit; thử lại khi InnoDB deadlock (2 collector gửi trùng URL)."""
    return ingest_news_item_with_retry(db, attempts=attempts, **kwargs)


def _slug_for_item(category_slug: str | None, cafef_news_type: int | None) -> str:
    if category_slug:
        return category_slug
    news_type = 0 if cafef_news_type is None else int(cafef_news_type)
    return CAFEF_NEWS_TYPE_SLUGS.get(news_type, _DEFAULT_CATEGORY_SLUG)


def _merge_same_url_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Gộp các item trùng URL trong 1 batch (gộp mã, ưu tiên nội dung có sẵn)."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for entry in entries:
        key = entry["source_url_hash"]
        if key not in merged:
            merged[key] = entry
            order.append(key)
            continue
        current = merged[key]
        current["item"]["stock_symbol"] = fit_symbol_list(
            merge_symbol_lists(
                current["item"].get("stock_symbol"),
                entry["item"].get("stock_symbol"),
            )
        )
        if not current.get("content") and entry.get("content"):
            current["content"] = entry["content"]
            current["detail_fetched"] = True
        if not current["item"].get("summary") and entry["item"].get("summary"):
            current["item"]["summary"] = entry["item"]["summary"]
        if not current.get("source_name") and entry.get("source_name"):
            current["source_name"] = entry["source_name"]
        seen_urls = {a["file_url"] for a in current["attachments"]}
        for attachment in entry["attachments"]:
            if attachment["file_url"] not in seen_urls:
                current["attachments"].append(attachment)
                seen_urls.add(attachment["file_url"])
                current["detail_fetched"] = True
    return [merged[key] for key in order]


def ingest_news_batch(
    db: Session, ctx: CollectorContext, payload: NewsBatchRequest
) -> dict[str, Any]:
    """Nhận batch tin tức đã chuẩn hoá từ collector (idempotent theo URL hash)."""
    settings = get_settings()
    if len(payload.items) > settings.COLLECTOR_MAX_NEWS_ITEMS:
        raise CollectorServiceError(
            f"Batch vượt quá {settings.COLLECTOR_MAX_NEWS_ITEMS} tin",
            status_code=422,
            code="too_many_items",
        )
    flags = _news_schema_flags(db)
    category_map = resolve_category_map(db)

    entries: list[dict[str, Any]] = []
    for item in payload.items:
        normalized_url = normalize_url(item.source_url)
        url_hash = make_url_hash(normalized_url)
        attachments = [attachment.model_dump() for attachment in item.attachments]
        entries.append(
            {
                "item": {
                    "source": item.source,
                    "source_name": item.source_name,
                    "source_url": normalized_url,
                    "source_url_hash": url_hash,
                    "title": item.title,
                    "summary": item.summary,
                    "published_at": _to_naive_utc(item.published_at),
                    "stock_symbol": item.stock_symbol,
                    "content_type": item.content_type or "article",
                    "thumbnail_url": item.thumbnail_url,
                    "cafef_news_type": item.cafef_news_type,
                },
                "source_url_hash": url_hash,
                "content": item.content,
                "source_name": item.source_name,
                "attachments": attachments,
                "detail_fetched": bool(item.content or attachments),
                "category_slug": _slug_for_item(
                    item.category_slug, item.cafef_news_type
                ),
            }
        )

    merged_entries = _merge_same_url_entries(entries)
    received = len(payload.items)
    deduplicated = received - len(merged_entries)
    created = 0
    updated = 0
    failed = 0
    notify_enqueued = 0
    created_ids: list[int] = []
    errors: list[dict[str, Any]] = []

    for index, entry in enumerate(merged_entries):
        try:
            category_id = category_map.get(entry["category_slug"])
            if category_id is None:
                raise _UnknownCategory(entry["category_slug"])
            # Transaction = 1 tin (news + attachments + hàng đợi thông báo);
            # tự thử lại khi InnoDB deadlock do 2 collector gửi trùng URL.
            outcome = _ingest_news_with_retry(
                db,
                item=entry["item"],
                category_id=int(category_id),
                content=entry["content"],
                source_name=entry["source_name"],
                attachments=entry["attachments"],
                has_hash=flags["has_hash"],
                has_attachments=flags["has_attachments"],
                detail_fetched=entry["detail_fetched"],
                has_notify_queue=flags["has_notify_queue"],
                enqueue_notify=True,
                max_notify_age_hours=settings.NEWS_NOTIFICATION_MAX_AGE_HOURS,
            )
            if outcome.get("news_id") and outcome.get("created"):
                created += 1
                created_ids.append(int(outcome["news_id"]))
            elif outcome.get("news_id"):
                updated += 1
            if outcome.get("notify_enqueued"):
                notify_enqueued += 1
        except _UnknownCategory as exc:
            db.rollback()
            failed += 1
            if len(errors) < _MAX_ERROR_ITEMS:
                errors.append(
                    {
                        "index": index,
                        "error": "unknown_category",
                        "category": str(exc)[:120],
                    }
                )
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            failed += 1
            if len(errors) < _MAX_ERROR_ITEMS:
                errors.append(
                    {"index": index, "error": "ingest_failed", "type": type(exc).__name__}
                )
            logger.exception(
                "Lỗi ingest tin collector=%s batch=%s index=%s",
                ctx.collector_id,
                payload.batch_id,
                index,
            )

    return {
        "batch_id": payload.batch_id,
        "received": received,
        "deduplicated": deduplicated,
        "created": created,
        "updated": updated,
        "failed": failed,
        "notify_enqueued": notify_enqueued,
        "news_ids": created_ids,
        "errors": errors,
    }


# ------------------------------------------------------- Nhận dữ liệu giá cổ phiếu
def _decimal_price(value: float | None) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("price_not_numeric") from None
    if not number.is_finite():
        raise ValueError("price_not_finite")
    return number


def _validate_price_values(
    values: dict[str, float | None]
) -> tuple[dict[str, float | None], str | None]:
    """Kiểm tra đơn vị VNĐ + độ chính xác; trả (giá trị đã chuẩn hoá, lỗi)."""
    try:
        ref = _decimal_price(values.get("reference_price"))
        cur = _decimal_price(values.get("current_price"))
        chg = _decimal_price(values.get("change_percent"))
    except ValueError as exc:
        return values, str(exc)
    if ref is None and cur is None:
        return values, "missing_price"
    for label, price in (("reference_price", ref), ("current_price", cur)):
        if price is None:
            continue
        if price < 0:
            return values, f"negative_{label}"
        if price > Decimal(str(_MAX_PRICE_VND)):
            return values, f"price_out_of_range_{label}"
        # Giá cổ phiếu VN tính bằng VNĐ (đã ×1000 từ CafeF). Giá dương < 100đ
        # gần như chắc chắn sai đơn vị (ví dụ gửi nhầm theo nghìn đồng).
        if Decimal("0") < price < Decimal("100"):
            return values, f"price_unit_suspected_{label}"
    if ref is not None and cur is not None and ref > 0 and cur > 0:
        ratio = max(ref, cur) / min(ref, cur)
        if ratio > Decimal("2"):
            return values, "price_ratio_out_of_range"
        computed = (cur - ref) / ref * Decimal("100")
        if abs(computed) > Decimal(str(_MAX_CHANGE_PERCENT)):
            return values, "change_percent_out_of_range"
        if chg is not None and abs(computed - chg) > Decimal("0.75"):
            chg = computed
    if chg is not None and abs(chg) > Decimal(str(_MAX_CHANGE_PERCENT)):
        return values, "change_percent_out_of_range"
    normalized = {
        "reference_price": float(ref.quantize(Decimal("0.01"))) if ref is not None else None,
        "current_price": float(cur.quantize(Decimal("0.01"))) if cur is not None else None,
        "change_percent": float(chg.quantize(Decimal("0.0001"))) if chg is not None else None,
    }
    return normalized, None


def _price_times(item: Any, stamp: datetime) -> tuple[datetime, datetime]:
    """Trả (source_time, fetched_at) dạng UTC-naive; phân biệt nguồn vs lấy về."""
    source = _to_naive_utc(item.source_time) or _to_naive_utc(item.fetched_at) or stamp
    fetched = _to_naive_utc(item.fetched_at) or stamp
    return source, fetched


def ingest_prices_batch(
    db: Session, ctx: CollectorContext, payload: PriceBatchRequest
) -> dict[str, Any]:
    """Nhận batch giá realtime: ưu tiên timestamp nguồn, không ghi đè giá mới hơn."""
    settings = get_settings()
    if len(payload.prices) > settings.COLLECTOR_MAX_PRICE_ITEMS:
        raise CollectorServiceError(
            f"Batch vượt quá {settings.COLLECTOR_MAX_PRICE_ITEMS} mã",
            status_code=422,
            code="too_many_items",
        )
    stamp = utcnow_naive()
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in payload.prices:
        source_time, fetched_at = _price_times(item, stamp)
        current = merged.get(item.symbol)
        if current is None:
            current = {
                "reference_price": None,
                "current_price": None,
                "change_percent": None,
                "source_time": source_time,
                "fetched_at": fetched_at,
            }
            merged[item.symbol] = current
            order.append(item.symbol)
        elif source_time >= current["source_time"]:
            current["source_time"] = source_time
            current["fetched_at"] = max(current["fetched_at"], fetched_at)
        for field in ("reference_price", "current_price", "change_percent"):
            value = getattr(item, field)
            if value is not None:
                current[field] = value

    updated = 0
    failed = 0
    stale_skipped = 0
    unknown: list[str] = []
    errors: list[dict[str, Any]] = []
    for symbol in order:
        values = merged[symbol]
        try:
            exists = db.execute(
                text("SELECT id FROM stocks WHERE symbol = :symbol LIMIT 1"),
                {"symbol": symbol},
            ).first()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            exists = None
            failed += 1
            if len(errors) < _MAX_ERROR_ITEMS:
                errors.append(
                    {"symbol": symbol, "error": "lookup_failed", "type": type(exc).__name__}
                )
            logger.exception(
                "Lỗi tra cứu giá collector=%s batch=%s symbol=%s",
                ctx.collector_id,
                payload.batch_id,
                symbol,
            )
            continue
        if exists is None:
            unknown.append(symbol)
            continue
        normalized, validation_error = _validate_price_values(values)
        if validation_error:
            failed += 1
            if len(errors) < _MAX_ERROR_ITEMS:
                errors.append(
                    {"symbol": symbol, "error": validation_error, "kind": "invalid"}
                )
            continue
        source_time = values["source_time"]
        fetched_at = values["fetched_at"]
        for attempt in range(2):
            try:
                row = (
                    db.execute(
                        text(
                            "SELECT id, price_source_at FROM stocks "
                            "WHERE symbol = :symbol LIMIT 1"
                        ),
                        {"symbol": symbol},
                    )
                    .mappings()
                    .first()
                )
                if row is None:
                    unknown.append(symbol)
                    break
                stored_source = _parse_dt(row["price_source_at"])
                if stored_source is not None and source_time < stored_source:
                    stale_skipped += 1
                    break
                result = db.execute(
                    text(
                        "UPDATE stocks SET "
                        "reference_price = COALESCE(:ref, reference_price), "
                        "current_price = COALESCE(:cur, current_price), "
                        "change_percent = COALESCE(:chg, change_percent), "
                        "price_source_at = :src, price_fetched_at = :fet, "
                        "price_updated_at = :now WHERE id = :id "
                        "AND (price_source_at IS NULL OR price_source_at <= :src)"
                    ),
                    {
                        "ref": normalized["reference_price"],
                        "cur": normalized["current_price"],
                        "chg": normalized["change_percent"],
                        "src": source_time,
                        "fet": fetched_at,
                        "now": stamp,
                        "id": int(row["id"]),
                    },
                )
                if result.rowcount == 0:
                    # MariaDB trả 0 khi giá trị không đổi HOẶC điều kiện không còn
                    # thoả (tiến trình khác vừa ghi bản mới hơn) ⇒ đọc lại để quyết.
                    fresh = (
                        db.execute(
                            text("SELECT price_source_at FROM stocks WHERE id = :id"),
                            {"id": int(row["id"])},
                        )
                        .mappings()
                        .first()
                    )
                    fresh_source = _parse_dt(fresh["price_source_at"]) if fresh else None
                    if fresh_source is not None and source_time < fresh_source:
                        db.commit()
                        stale_skipped += 1
                        break
                db.commit()
                updated += 1
                break
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                if attempt == 0:
                    continue
                failed += 1
                if len(errors) < _MAX_ERROR_ITEMS:
                    errors.append(
                        {
                            "symbol": symbol,
                            "error": "update_failed",
                            "type": type(exc).__name__,
                        }
                    )
                logger.exception(
                    "Lỗi ingest giá collector=%s batch=%s symbol=%s",
                    ctx.collector_id,
                    payload.batch_id,
                    symbol,
                )
                break

    return {
        "batch_id": payload.batch_id,
        "received": len(payload.prices),
        "updated": updated,
        "skipped": len(unknown) + stale_skipped,
        "stale_skipped": stale_skipped,
        "unknown_symbols": unknown[:50],
        "failed": failed,
        "errors": errors,
    }


# ------------------------------------------ Nhận hồ sơ doanh nghiệp (CafeF)
def ingest_company_profiles_batch(
    db: Session, ctx: CollectorContext, payload: CompanyProfileBatchRequest
) -> dict[str, Any]:
    """Cập nhật ``stocks.website/description/url_logo`` (COALESCE, không xoá dữ liệu cũ)."""
    settings = get_settings()
    if len(payload.profiles) > settings.COLLECTOR_MAX_PROFILE_ITEMS:
        raise CollectorServiceError(
            f"Batch vượt quá {settings.COLLECTOR_MAX_PROFILE_ITEMS} hồ sơ",
            status_code=422,
            code="too_many_items",
        )
    updated = 0
    failed = 0
    unknown: list[str] = []
    errors: list[dict[str, Any]] = []
    for item in payload.profiles:
        try:
            row = db.execute(
                text("SELECT id FROM stocks WHERE symbol = :symbol LIMIT 1"),
                {"symbol": item.symbol},
            ).first()
            if row is None:
                unknown.append(item.symbol)
                continue
            logo_url = item.logo_url
            if logo_url and not logo_url.lower().startswith(("http://", "https://")):
                logo_url = f"{_DEFAULT_LOGO_BASE_URL}{logo_url.lstrip('/')}"
            db.execute(
                text(
                    "UPDATE stocks SET "
                    "website = COALESCE(:website, website), "
                    "description = COALESCE(:description, description), "
                    "url_logo = COALESCE(:logo, url_logo) WHERE id = :id"
                ),
                {
                    "website": (item.website or "").strip() or None,
                    "description": (item.description or "").strip() or None,
                    "logo": logo_url,
                    "id": int(row[0]),
                },
            )
            db.commit()
            updated += 1
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            failed += 1
            if len(errors) < _MAX_ERROR_ITEMS:
                errors.append(
                    {"symbol": item.symbol, "error": "update_failed", "type": type(exc).__name__}
                )
            logger.exception(
                "Lỗi ingest hồ sơ collector=%s batch=%s symbol=%s",
                ctx.collector_id,
                payload.batch_id,
                item.symbol,
            )
    return {
        "batch_id": payload.batch_id,
        "received": len(payload.profiles),
        "updated": updated,
        "skipped": len(unknown),
        "unknown_symbols": unknown[:50],
        "failed": failed,
        "errors": errors,
    }


# ------------------------------------------------ Nhận lịch sự kiện (CafeF)
def _to_vn_naive(value: datetime | None) -> datetime | None:
    """Chuẩn hoá về giờ Việt Nam dạng naive (giống dữ liệu ``stock_events`` cũ)."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(VN_TZ).replace(tzinfo=None)


def ingest_events_batch(
    db: Session, ctx: CollectorContext, payload: StockEventBatchRequest
) -> dict[str, Any]:
    """Nhận sự kiện doanh nghiệp → ``stock_events`` + ``stock_event_details``."""
    settings = get_settings()
    if len(payload.events) > settings.COLLECTOR_MAX_EVENT_ITEMS:
        raise CollectorServiceError(
            f"Batch vượt quá {settings.COLLECTOR_MAX_EVENT_ITEMS} sự kiện",
            status_code=422,
            code="too_many_items",
        )
    created = 0
    duplicates = 0
    failed = 0
    unknown: list[str] = []
    errors: list[dict[str, Any]] = []
    known_symbols: set[str] = set()
    try:
        known_symbols = {
            str(row[0]).strip().upper()
            for row in db.execute(text("SELECT symbol FROM stocks")).all()
        }
    except SQLAlchemyError:
        known_symbols = set()
    for item in payload.events:
        event_time = _to_vn_naive(item.event_time)
        try:
            if known_symbols and item.symbol not in known_symbols:
                unknown.append(item.symbol)
                continue
            event_type = str(item.event_type)[:100]
            existing = db.execute(
                text(
                    "SELECT id FROM stock_events WHERE symbol = :symbol "
                    "AND event_datetime = :event_time AND event_type = :event_type "
                    "LIMIT 1"
                ),
                {
                    "symbol": item.symbol,
                    "event_time": event_time,
                    "event_type": event_type,
                },
            ).first()
            if existing is not None:
                event_id = int(existing[0])
                duplicates += 1
            else:
                event_id = 0
                result = db.execute(
                    text(
                        "INSERT INTO stock_events (symbol, event_datetime, "
                        "event_type, source) VALUES (:symbol, :event_time, "
                        ":event_type, :source)"
                    ),
                    {
                        "symbol": item.symbol,
                        "event_time": event_time,
                        "event_type": event_type,
                        "source": "CAFEF",
                    },
                )
                if result.lastrowid:
                    event_id = int(result.lastrowid)
                else:
                    row = db.execute(
                        text(
                            "SELECT id FROM stock_events WHERE symbol = :symbol "
                            "AND event_datetime = :event_time "
                            "AND event_type = :event_type ORDER BY id DESC LIMIT 1"
                        ),
                        {
                            "symbol": item.symbol,
                            "event_time": event_time,
                            "event_type": event_type,
                        },
                    ).first()
                    event_id = int(row[0]) if row else 0
                created += 1
            if item.contents and event_id:
                db.execute(
                    text("DELETE FROM stock_event_details WHERE event_id = :event_id"),
                    {"event_id": event_id},
                )
                for order, content in enumerate(item.contents[:20]):
                    db.execute(
                        text(
                            "INSERT INTO stock_event_details (event_id, content, "
                            "sort_order) VALUES (:event_id, :content, :sort_order)"
                        ),
                        {
                            "event_id": event_id,
                            "content": content,
                            "sort_order": order,
                        },
                    )
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            failed += 1
            if len(errors) < _MAX_ERROR_ITEMS:
                errors.append(
                    {
                        "symbol": item.symbol,
                        "event_type": item.event_type,
                        "error": "insert_failed",
                        "type": type(exc).__name__,
                    }
                )
            logger.exception(
                "Lỗi ingest sự kiện collector=%s batch=%s symbol=%s",
                ctx.collector_id,
                payload.batch_id,
                item.symbol,
            )
    return {
        "batch_id": payload.batch_id,
        "received": len(payload.events),
        "created": created,
        "updated": duplicates,
        "skipped": len(unknown),
        "unknown_symbols": unknown[:50],
        "failed": failed,
        "errors": errors,
    }


# ------------------------------------ Nhận chỉ số tài chính (CafeF BCTC)
def _upsert_metric_definition(
    db: Session, *, code: str, name: str, metric_number: int
) -> None:
    row = db.execute(
        text("SELECT id FROM financial_metric_definitions WHERE code = :code LIMIT 1"),
        {"code": code},
    ).first()
    if row is None:
        db.execute(
            text(
                "INSERT INTO financial_metric_definitions (code, name, metric_number) "
                "VALUES (:code, :name, :number)"
            ),
            {"code": code, "name": name, "number": int(metric_number)},
        )
    else:
        db.execute(
            text(
                "UPDATE financial_metric_definitions SET name = :name, "
                "metric_number = :number, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = :id"
            ),
            {"name": name, "number": int(metric_number), "id": int(row[0])},
        )


def _upsert_financial_metric(
    db: Session,
    *,
    symbol: str,
    code: str,
    value: float,
    fiscal_year: int,
    fiscal_quarter: int,
    period_type: str,
    data_time: datetime | None,
) -> None:
    params = {
        "symbol": symbol,
        "code": code,
        "value": value,
        "fy": int(fiscal_year),
        "fq": int(fiscal_quarter),
        "pt": period_type,
        "dt": data_time,
    }
    row = db.execute(
        text(
            "SELECT id FROM stock_financial_metrics WHERE symbol = :symbol "
            "AND metric_code = :code AND fiscal_year = :fy "
            "AND fiscal_quarter = :fq LIMIT 1"
        ),
        params,
    ).first()
    if row is None:
        db.execute(
            text(
                "INSERT INTO stock_financial_metrics (symbol, fiscal_year, "
                "fiscal_quarter, period_type, data_time, metric_code, "
                "metric_value, source) VALUES (:symbol, :fy, :fq, :pt, :dt, "
                ":code, :value, 'CAFEF')"
            ),
            params,
        )
    else:
        db.execute(
            text(
                "UPDATE stock_financial_metrics SET metric_value = :value, "
                "period_type = :pt, data_time = :dt, source = 'CAFEF' "
                "WHERE id = :id"
            ),
            {**params, "id": int(row[0])},
        )


def ingest_financial_indicators_batch(
    db: Session, ctx: CollectorContext, payload: FinancialIndicatorBatchRequest
) -> dict[str, Any]:
    """Nhận chỉ số tài chính theo kỳ → ``stock_financial_metrics`` (+ definitions)."""
    settings = get_settings()
    if len(payload.items) > settings.COLLECTOR_MAX_FINANCIAL_ITEMS:
        raise CollectorServiceError(
            f"Batch vượt quá {settings.COLLECTOR_MAX_FINANCIAL_ITEMS} kỳ",
            status_code=422,
            code="too_many_items",
        )
    definitions_written = 0
    if payload.definitions:
        try:
            for definition in payload.definitions[:1000]:
                _upsert_metric_definition(
                    db,
                    code=definition.code,
                    name=definition.name,
                    metric_number=definition.metric_number,
                )
                definitions_written += 1
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            definitions_written = 0
            logger.exception("Lỗi upsert định nghĩa chỉ tiêu tài chính")
    known_symbols: set[str] = set()
    try:
        known_symbols = {
            str(row[0]).strip().upper()
            for row in db.execute(text("SELECT symbol FROM stocks")).all()
        }
    except SQLAlchemyError:
        known_symbols = set()
    created = updated = failed = skipped_empty = metrics_written = 0
    unknown: list[str] = []
    errors: list[dict[str, Any]] = []
    for item in payload.items:
        try:
            if known_symbols and item.symbol not in known_symbols:
                unknown.append(item.symbol)
                continue
            period_type = (
                item.period_type
                or ("QUARTER" if int(item.fiscal_quarter) > 0 else "YEAR")
            )[:20]
            data_time = _to_naive_utc(item.data_time)
            existing_count = int(
                db.execute(
                    text(
                        "SELECT COUNT(*) FROM stock_financial_metrics "
                        "WHERE symbol = :symbol AND fiscal_year = :fy "
                        "AND fiscal_quarter = :fq"
                    ),
                    {
                        "symbol": item.symbol,
                        "fy": int(item.fiscal_year),
                        "fq": int(item.fiscal_quarter),
                    },
                ).scalar()
                or 0
            )
            written_here = 0
            for code, value in item.metrics.items():
                if value is None:
                    continue
                number = float(value)
                if not math.isfinite(number) or abs(number) > 1e18:
                    raise ValueError("metric_value_invalid")
                _upsert_financial_metric(
                    db,
                    symbol=item.symbol,
                    code=code,
                    value=number,
                    fiscal_year=item.fiscal_year,
                    fiscal_quarter=item.fiscal_quarter,
                    period_type=period_type,
                    data_time=data_time,
                )
                written_here += 1
            db.commit()
            metrics_written += written_here
            if written_here == 0:
                skipped_empty += 1
            elif existing_count > 0:
                updated += 1
            else:
                created += 1
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            failed += 1
            if len(errors) < _MAX_ERROR_ITEMS:
                errors.append(
                    {
                        "symbol": item.symbol,
                        "fiscal_year": int(item.fiscal_year),
                        "fiscal_quarter": int(item.fiscal_quarter),
                        "error": "metric_write_failed",
                        "type": type(exc).__name__,
                    }
                )
            logger.exception(
                "Lỗi ingest chỉ số tài chính collector=%s batch=%s symbol=%s",
                ctx.collector_id,
                payload.batch_id,
                item.symbol,
            )
    return {
        "batch_id": payload.batch_id,
        "received": len(payload.items),
        "definitions_upserted": definitions_written,
        "created": created,
        "updated": updated,
        "metrics_written": metrics_written,
        "skipped": len(unknown) + skipped_empty,
        "unknown_symbols": unknown[:50],
        "failed": failed,
        "errors": errors,
    }


def prune_collector_operations(
    db: Session, *, now: datetime | None = None
) -> dict[str, int]:
    """Retention cho bảng vận hành collector (KHÔNG chạm dữ liệu nghiệp vụ)."""
    settings = get_settings()
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    job_cutoff = stamp - timedelta(days=settings.COLLECTOR_JOB_RETENTION_DAYS)
    jobs = db.execute(
        text(
            "DELETE FROM collector_jobs WHERE status IN "
            "('done', 'partial', 'pending_delivery', 'failed', 'cancelled') "
            "AND COALESCE(finished_at, updated_at, created_at) < :cutoff"
        ),
        {"cutoff": job_cutoff},
    )
    result_cutoff = stamp - timedelta(days=settings.COLLECTOR_RESULT_RETENTION_DAYS)
    results = db.execute(
        text("DELETE FROM collector_sync_results WHERE created_at < :cutoff"),
        {"cutoff": result_cutoff},
    )
    nonces = db.execute(
        text("DELETE FROM collector_request_nonces WHERE expires_at < :now"),
        {"now": stamp},
    )
    db.commit()
    return {
        "jobs_deleted": int(jobs.rowcount or 0),
        "results_deleted": int(results.rowcount or 0),
        "nonces_deleted": int(nonces.rowcount or 0),
    }


# ------------------------------------------------------------------- Vận hành
def collector_status_snapshot(db: Session) -> dict[str, Any]:
    """Tóm tắt trạng thái collector/API cho CLI vận hành (không chứa secret)."""
    settings = get_settings()
    snapshot: dict[str, Any] = {
        "feature_enabled": bool(settings.COLLECTOR_API_ENABLED),
        "master_key_set": bool(settings.COLLECTOR_MASTER_KEY),
        "credentials": {"total": 0, "active": 0},
        "heartbeats_recent": 0,
        "jobs": {"queued": 0, "leased": 0, "done": 0, "failed": 0},
        "notify_queue": {},
        "last_results": [],
    }
    try:
        rows = db.execute(
            text(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN is_active = 1 AND revoked_at IS NULL THEN 1 ELSE 0 END) "
                "AS active FROM collector_credentials"
            )
        ).mappings().first()
        if rows:
            snapshot["credentials"] = {
                "total": int(rows["total"] or 0),
                "active": int(rows["active"] or 0),
            }
    except SQLAlchemyError:
        pass
    try:
        snapshot["heartbeats_recent"] = int(
            db.execute(
                text(
                    "SELECT COUNT(DISTINCT collector_id) FROM collector_heartbeats "
                    "WHERE collected_at >= :cutoff"
                ),
                {
                    "cutoff": utcnow_naive()
                    - timedelta(seconds=settings.COLLECTOR_HEARTBEAT_STALE_SECONDS)
                },
            ).scalar()
            or 0
        )
    except SQLAlchemyError:
        pass
    try:
        for row in db.execute(
            text("SELECT status, COUNT(*) AS total FROM collector_jobs GROUP BY status")
        ).mappings().all():
            key = str(row["status"])
            if key in snapshot["jobs"]:
                snapshot["jobs"][key] = int(row["total"] or 0)
    except SQLAlchemyError:
        pass
    try:
        snapshot["notify_queue"] = queue_stats(db)
    except Exception:  # noqa: BLE001
        snapshot["notify_queue"] = {}
    try:
        snapshot["last_results"] = [
            {
                "job_id": row["job_id"],
                "job_type": row["job_type"],
                "status": row["status"],
                "records_affected": int(row["records_affected"] or 0),
                "failed": int(row["failed"] or 0),
                "created_at": _iso(_parse_dt(row["created_at"])),
            }
            for row in db.execute(
                text(
                    "SELECT job_id, job_type, status, records_affected, failed, "
                    "created_at FROM collector_sync_results "
                    "ORDER BY id DESC LIMIT 5"
                )
            )
            .mappings()
            .all()
        ]
    except SQLAlchemyError:
        pass
    return snapshot


__all__ = [
    "CollectorServiceError",
    "JOB_STATUS_CANCELLED",
    "JOB_STATUS_DONE",
    "JOB_STATUS_FAILED",
    "JOB_STATUS_LEASED",
    "JOB_STATUS_PARTIAL",
    "JOB_STATUS_PENDING",
    "JOB_STATUS_QUEUED",
    "JOB_TYPE_COMPANY_PROFILE",
    "JOB_TYPE_EVENTS",
    "JOB_TYPE_FINANCIAL",
    "JOB_TYPE_NEWS",
    "JOB_TYPE_PRICES",
    "SUPPORTED_JOB_TYPES",
    "TERMINAL_JOB_STATUSES",
    "build_collector_config",
    "claim_job",
    "collector_status_snapshot",
    "complete_job",
    "create_job",
    "default_task_schedules",
    "ensure_due_jobs",
    "get_task_schedules",
    "ingest_company_profiles_batch",
    "ingest_events_batch",
    "ingest_financial_indicators_batch",
    "ingest_news_batch",
    "ingest_prices_batch",
    "is_schedule_active",
    "prune_collector_operations",
    "recover_interrupted_jobs",
    "record_heartbeat",
    "update_job_progress",
    "upsert_task_schedule",
    "utcnow_naive",
]
