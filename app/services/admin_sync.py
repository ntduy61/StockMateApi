"""Nghiệp vụ API quản trị Trung tâm đồng bộ dữ liệu (ADMIN05B / TASK 03).

Nguyên tắc:
- **Chỉ đọc/tổng hợp** từ bảng collector + bảng dữ liệu thật; không tạo dữ liệu giả.
- **Không trả credential/secret**: không trả ``collector_secret``, ``COLLECTOR_MASTER_KEY``,
  ``lease_token`` hay thông tin kết nối database.
- Thao tác thay đổi (chạy ngay, sửa lịch, hủy/retry job) ghi audit cùng transaction
  (``audited_transaction``) — audit lỗi ⇒ rollback + 503.
- SQL tương thích MariaDB 10.1.48 (không CTE/window/JSON).
- Truy vấn tổng hợp có TTL cache ngắn để giữ RAM VPS 2GB.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import re
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.market_calendar import MarketCalendar
from app.models.models import User
from app.services import collector_service as collector
from app.services.admin_audit import (
    ACTION_SYNC_JOB_CANCEL,
    ACTION_SYNC_JOB_RETRY,
    ACTION_SYNC_RUN,
    ACTION_SYNC_SCHEDULE_UPDATE,
    record_admin_audit,
)
from app.services.admin_common import (
    AdminActionError,
    audited_transaction,
    clamp_page,
    total_pages,
)
from app.services.news_notify_queue import queue_stats

logger = logging.getLogger(__name__)

_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,10}$")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_JOB_TYPE_VALUES = tuple(collector.SUPPORTED_JOB_TYPES)
_JOB_STATUS_FILTERS = ("all",) + tuple(collector.JOB_STATUS_VALUES)

#: Cache in-process ngắn hạn cho tổng hợp (không dùng khi APP_ENV=testing).
_OVERVIEW_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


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


def _parse_json(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _cache_enabled() -> bool:
    settings = get_settings()
    return (
        settings.ADMIN_SYNC_CACHE_TTL_SECONDS > 0
        and str(settings.APP_ENV).lower() != "testing"
    )


def _cached_overview(key: str, factory) -> dict[str, Any]:
    if not _cache_enabled():
        return factory()
    ttl = get_settings().ADMIN_SYNC_CACHE_TTL_SECONDS
    now = time.monotonic()
    entry = _OVERVIEW_CACHE.get(key)
    if entry and now - entry[0] < ttl:
        return entry[1]
    value = factory()
    _OVERVIEW_CACHE[key] = (now, value)
    # Giữ cache nhỏ (chỉ 1-2 entry DB hiện hành).
    if len(_OVERVIEW_CACHE) > 8:
        for stale_key in list(_OVERVIEW_CACHE)[:-4]:
            _OVERVIEW_CACHE.pop(stale_key, None)
    return value


def clear_overview_cache() -> None:
    _OVERVIEW_CACHE.clear()


def _latest_heartbeats(db: Session) -> list[dict[str, Any]]:
    try:
        rows = (
            db.execute(
                text(
                    "SELECT h.collector_id, h.collected_at, h.queue_pending, "
                    "h.queue_bytes, h.queue_dead, h.last_error, h.version, "
                    "h.hostname, h.uptime_seconds, h.cpu_percent, "
                    "h.memory_percent, h.mem_used_bytes, h.mem_total_bytes, "
                    "h.disk_percent, h.disk_free_bytes, h.disk_total_bytes, "
                    "h.load_avg_1m FROM collector_heartbeats h "
                    "INNER JOIN (SELECT collector_id, MAX(id) AS max_id "
                    "FROM collector_heartbeats GROUP BY collector_id) latest "
                    "ON h.id = latest.max_id"
                )
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]
    except SQLAlchemyError:
        return []


def _credentials(db: Session) -> list[dict[str, Any]]:
    try:
        rows = (
            db.execute(
                text(
                    "SELECT collector_id, name, is_active, revoked_at, last_seen_at, "
                    "last_ip, notes FROM collector_credentials ORDER BY collector_id"
                )
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]
    except SQLAlchemyError:
        return []

def _collector_payload(
    credential: dict[str, Any],
    heartbeat: dict[str, Any] | None,
    *,
    now: datetime,
    stale_seconds: int,
) -> dict[str, Any]:
    last_hb = _parse_dt(heartbeat["collected_at"]) if heartbeat else None
    online = bool(
        last_hb is not None and (now - last_hb).total_seconds() <= stale_seconds
    )
    credential_online = bool(
        credential.get("last_seen_at")
        and now - (_parse_dt(credential["last_seen_at"]) or datetime.min)
        <= timedelta(seconds=stale_seconds)
    )
    resources = None
    if heartbeat:
        resources = {
            "cpu_percent": _num(heartbeat.get("cpu_percent")),
            "memory_percent": _num(heartbeat.get("memory_percent")),
            "mem_used_bytes": _int(heartbeat.get("mem_used_bytes")) or None,
            "mem_total_bytes": _int(heartbeat.get("mem_total_bytes")) or None,
            "disk_percent": _num(heartbeat.get("disk_percent")),
            "disk_free_bytes": _int(heartbeat.get("disk_free_bytes")) or None,
            "disk_total_bytes": _int(heartbeat.get("disk_total_bytes")) or None,
            "load_avg_1m": _num(heartbeat.get("load_avg_1m")),
        }
    return {
        "collector_id": credential["collector_id"],
        "name": credential.get("name"),
        "is_active": bool(int(credential.get("is_active") or 0))
        and credential.get("revoked_at") is None,
        "revoked_at": _iso(_parse_dt(credential.get("revoked_at"))),
        "online": bool(online and credential.get("revoked_at") is None),
        "api_seen_online": bool(
            credential_online and credential.get("revoked_at") is None
        ),
        "last_heartbeat": _iso(last_hb),
        "last_seen_at": _iso(_parse_dt(credential.get("last_seen_at"))),
        "last_ip": credential.get("last_ip"),
        "version": heartbeat.get("version") if heartbeat else None,
        "hostname": heartbeat.get("hostname") if heartbeat else None,
        "uptime_seconds": _int(heartbeat.get("uptime_seconds")) if heartbeat else None,
        "resources": resources,
        "queue": {
            "pending": _int(heartbeat.get("queue_pending")) if heartbeat else 0,
            "bytes": _int(heartbeat.get("queue_bytes")) if heartbeat else 0,
            "dead": _int(heartbeat.get("queue_dead")) if heartbeat else 0,
        },
        "last_error": heartbeat.get("last_error") if heartbeat else None,
    }


def _collectors_with_heartbeat(
    db: Session, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    settings = get_settings()
    stamp = (now or collector.utcnow_naive()).replace(tzinfo=None)
    heartbeats = {row["collector_id"]: row for row in _latest_heartbeats(db)}
    result: list[dict[str, Any]] = []
    for credential in _credentials(db):
        result.append(
            _collector_payload(
                credential,
                heartbeats.get(credential["collector_id"]),
                now=stamp,
                stale_seconds=settings.COLLECTOR_HEARTBEAT_STALE_SECONDS,
            )
        )
    known = {item["collector_id"] for item in result}
    for collector_id, heartbeat in heartbeats.items():
        if collector_id in known:
            continue
        result.append(
            _collector_payload(
                {
                    "collector_id": collector_id,
                    "name": None,
                    "is_active": 0,
                    "revoked_at": None,
                    "last_seen_at": None,
                    "last_ip": None,
                },
                heartbeat,
                now=stamp,
                stale_seconds=settings.COLLECTOR_HEARTBEAT_STALE_SECONDS,
            )
        )
    return result


def get_sync_collectors(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """Danh sách collector + trạng thái online/offline + tài nguyên từ heartbeat thật."""
    settings = get_settings()
    collectors = _collectors_with_heartbeat(db, now=now)
    return {
        "generated_at": collector.utcnow_naive().isoformat(),
        "stale_seconds": settings.COLLECTOR_HEARTBEAT_STALE_SECONDS,
        "allowed_tasks": list(collector.SUPPORTED_JOB_TYPES),
        "collectors": collectors,
        "online_count": sum(1 for item in collectors if item["online"]),
        "total_count": len(collectors),
        "read_only": True,
    }


def get_heartbeat_series(
    db: Session, collector_id: str, *, limit: int | None = None
) -> dict[str, Any]:
    """Chuỗi heartbeat gần nhất của 1 collector (biểu đồ RAM/CPU thật)."""
    settings = get_settings()
    size = int(limit or settings.ADMIN_SYNC_HEARTBEAT_SERIES)
    size = max(5, min(size, 360))
    try:
        rows = (
            db.execute(
                text(
                    "SELECT id, collected_at, cpu_percent, memory_percent, "
                    "mem_used_bytes, mem_total_bytes, disk_percent, "
                    "queue_pending, queue_dead FROM collector_heartbeats "
                    "WHERE collector_id = :cid ORDER BY id DESC LIMIT :limit"
                ),
                {"cid": collector_id, "limit": size},
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        rows = []
    points = [
        {
            "collected_at": _iso(_parse_dt(row["collected_at"])),
            "cpu_percent": _num(row["cpu_percent"]),
            "memory_percent": _num(row["memory_percent"]),
            "mem_used_bytes": _int(row["mem_used_bytes"]) or None,
            "mem_total_bytes": _int(row["mem_total_bytes"]) or None,
            "disk_percent": _num(row["disk_percent"]),
            "queue_pending": _int(row["queue_pending"]),
            "queue_dead": _int(row["queue_dead"]),
        }
        for row in reversed(rows)
    ]
    return {
        "collector_id": collector_id,
        "points": points,
        "count": len(points),
        "source": "collector_heartbeats",
    }


def get_sync_outbox(db: Session) -> dict[str, Any]:
    """Trạng thái SQLite outbox của từng collector (từ heartbeat thật gần nhất)."""
    collectors = _collectors_with_heartbeat(db)
    items = [
        {
            "collector_id": item["collector_id"],
            "online": item["online"],
            "last_heartbeat": item["last_heartbeat"],
            "pending": item["queue"]["pending"],
            "bytes": item["queue"]["bytes"],
            "dead": item["queue"]["dead"],
            "last_error": item["last_error"],
        }
        for item in collectors
    ]
    return {
        "source": "collector_heartbeats",
        "note": "Số liệu do chính collector báo trong heartbeat gần nhất.",
        "collectors": items,
        "total_pending": sum(item["pending"] for item in items),
        "total_dead": sum(item["dead"] for item in items),
        "total_bytes": sum(item["bytes"] for item in items),
    }


def get_sync_notify_queue(db: Session, *, limit: int = 20) -> dict[str, Any]:
    """Trạng thái hàng đợi Notify bền vững (chỉ đọc, không lộ token)."""
    try:
        stats = queue_stats(db)
    except Exception:  # noqa: BLE001
        stats = {}
    rows: list[dict[str, Any]] = []
    try:
        rows = [
            {
                "id": _int(row["id"]),
                "news_id": _int(row["news_id"]),
                "status": row["status"],
                "attempts": _int(row["attempts"]),
                "next_retry_at": _iso(_parse_dt(row["next_retry_at"])),
                "last_error": row["last_error"],
                "created_at": _iso(_parse_dt(row["created_at"])),
                "updated_at": _iso(_parse_dt(row["updated_at"])),
            }
            for row in db.execute(
                text(
                    "SELECT id, news_id, status, attempts, next_retry_at, "
                    "last_error, created_at, updated_at FROM news_notify_queue "
                    "ORDER BY id DESC LIMIT :limit"
                ),
                {"limit": max(1, min(int(limit or 20), 100))},
            )
            .mappings()
            .all()
        ]
    except SQLAlchemyError:
        rows = []
    return {"stats": stats, "recent": rows, "read_only": True}


_JOB_SELECT = (
    "SELECT id, job_type, status, collector_id, priority, attempts, max_attempts, "
    "created_at, updated_at, started_at, finished_at, lease_expires_at, result, "
    "cancel_requested, progress_current, progress_total, progress_message, "
    "progress_updated_at FROM collector_jobs"
)


def _job_item(row: dict[str, Any], *, include_result: bool = True) -> dict[str, Any]:
    result = _parse_json(row.get("result"))
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    item: dict[str, Any] = {
        "id": _int(row.get("id")),
        "job_type": row.get("job_type"),
        "status": row.get("status"),
        "collector_id": row.get("collector_id"),
        "priority": _int(row.get("priority"), 100),
        "attempts": _int(row.get("attempts")),
        "max_attempts": _int(row.get("max_attempts")),
        "cancel_requested": bool(int(row.get("cancel_requested") or 0)),
        "created_at": _iso(_parse_dt(row.get("created_at"))),
        "updated_at": _iso(_parse_dt(row.get("updated_at"))),
        "started_at": _iso(_parse_dt(row.get("started_at"))),
        "finished_at": _iso(_parse_dt(row.get("finished_at"))),
        "lease_expires_at": _iso(_parse_dt(row.get("lease_expires_at"))),
        "progress": {
            "current": _int(row.get("progress_current")),
            "total": _int(row.get("progress_total")),
            "message": row.get("progress_message"),
            "updated_at": _iso(_parse_dt(row.get("progress_updated_at"))),
        },
    }
    if include_result:
        item["result"] = {
            "status": result.get("status"),
            "records_affected": _int(result.get("records_affected")),
            "failed": _int(result.get("failed")),
            "duration_ms": _int(result.get("duration_ms")) or None,
            "message": result.get("message"),
            "stats": stats,
            "cancelled_by_admin": bool(result.get("cancelled_by_admin")),
        }
    return item


def list_sync_jobs(
    db: Session,
    *,
    job_type: str | None = None,
    status: str = "all",
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """Lịch sử job đồng bộ (phân trang backend)."""
    if job_type is not None and job_type not in _JOB_TYPE_VALUES:
        raise AdminActionError(422, "job_type không hợp lệ")
    if status not in _JOB_STATUS_FILTERS:
        raise AdminActionError(422, "status không hợp lệ")
    safe_page, safe_size = clamp_page(page, page_size)
    where: list[str] = []
    params: dict[str, Any] = {}
    if job_type:
        where.append("job_type = :jt")
        params["jt"] = job_type
    if status != "all":
        where.append("status = :st")
        params["st"] = status
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    try:
        total = _int(
            db.execute(text(f"SELECT COUNT(*) FROM collector_jobs{clause}"), params).scalar()
        )
        rows = (
            db.execute(
                text(
                    f"{_JOB_SELECT}{clause} ORDER BY id DESC "
                    "LIMIT :limit OFFSET :offset"
                ),
                {**params, "limit": safe_size, "offset": (safe_page - 1) * safe_size},
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        total, rows = 0, []
    return {
        "items": [_job_item(dict(row)) for row in rows],
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": total_pages(total, safe_size),
        "filters": {"job_type": job_type or "all", "status": status},
        "read_only": True,
    }


def get_sync_job_detail(db: Session, job_id: int) -> dict[str, Any]:
    """Chi tiết 1 job: tiến độ, payload, kết quả, lịch sử báo cáo (không có lease_token)."""
    row = (
        db.execute(text(f"{_JOB_SELECT} WHERE id = :id"), {"id": int(job_id)})
        .mappings()
        .first()
    )
    if not row:
        raise AdminActionError(404, "Job không tồn tại")
    detail = _job_item(dict(row))
    payload = _parse_json(
        db.execute(
            text("SELECT payload FROM collector_jobs WHERE id = :id"),
            {"id": int(job_id)},
        ).scalar()
    )
    symbols = payload.get("symbols") if isinstance(payload.get("symbols"), list) else []
    detail["payload"] = {
        "symbols": symbols[:200],
        "symbols_total": len(symbols),
        "chunk_index": payload.get("chunk_index"),
        "total_symbols": payload.get("total_symbols"),
        "pages": payload.get("pages"),
        "page_size": payload.get("page_size"),
        "max_items": payload.get("max_items"),
    }
    history: list[dict[str, Any]] = []
    try:
        history = [
            {
                "id": _int(item["id"]),
                "status": item["status"],
                "records_affected": _int(item["records_affected"]),
                "failed": _int(item["failed"]),
                "duration_ms": _int(item["duration_ms"]) or None,
                "message": item["message"],
                "created_at": _iso(_parse_dt(item["created_at"])),
                "stats": _parse_json(item.get("details")).get("stats", {}),
            }
            for item in db.execute(
                text(
                    "SELECT id, status, records_affected, failed, duration_ms, "
                    "message, details, created_at FROM collector_sync_results "
                    "WHERE job_id = :id ORDER BY id DESC LIMIT 20"
                ),
                {"id": int(job_id)},
            )
            .mappings()
            .all()
        ]
    except SQLAlchemyError:
        history = []
    detail["history"] = history
    detail["read_only"] = True
    return detail


def get_sync_errors(db: Session, *, limit: int = 30) -> dict[str, Any]:
    """Nhật ký lỗi gần đây: báo cáo collector + sync_logs + heartbeat last_error."""
    size = max(1, min(int(limit or 30), 100))
    entries: list[dict[str, Any]] = []
    try:
        for row in (
            db.execute(
                text(
                    "SELECT job_id, job_type, status, records_affected, failed, "
                    "message, created_at FROM collector_sync_results "
                    "WHERE status <> 'success' ORDER BY id DESC LIMIT :limit"
                ),
                {"limit": size},
            )
            .mappings()
            .all()
        ):
            entries.append(
                {
                    "source": "collector_result",
                    "timestamp": _iso(_parse_dt(row["created_at"])),
                    "task_name": f"collector_{row['job_type']}",
                    "job_id": _int(row["job_id"]) or None,
                    "status": row["status"],
                    "records_affected": _int(row["records_affected"]),
                    "failed": _int(row["failed"]),
                    "message": row["message"],
                }
            )
    except SQLAlchemyError:
        pass
    try:
        for row in (
            db.execute(
                text(
                    "SELECT id, task_name, symbol, status, records_affected, "
                    "error_message, finished_at, started_at FROM sync_logs "
                    "WHERE status NOT IN ('success', 'running') "
                    "ORDER BY id DESC LIMIT :limit"
                ),
                {"limit": size},
            )
            .mappings()
            .all()
        ):
            entries.append(
                {
                    "source": "sync_log",
                    "timestamp": _iso(
                        _parse_dt(row["finished_at"]) or _parse_dt(row["started_at"])
                    ),
                    "task_name": row["task_name"],
                    "symbol": row["symbol"],
                    "status": row["status"],
                    "records_affected": _int(row["records_affected"]),
                    "message": row["error_message"],
                }
            )
    except SQLAlchemyError:
        pass
    try:
        for row in (
            db.execute(
                text(
                    "SELECT collector_id, collected_at, last_error "
                    "FROM collector_heartbeats "
                    "WHERE last_error IS NOT NULL AND last_error <> '' "
                    "ORDER BY id DESC LIMIT :limit"
                ),
                {"limit": size},
            )
            .mappings()
            .all()
        ):
            entries.append(
                {
                    "source": "heartbeat",
                    "timestamp": _iso(_parse_dt(row["collected_at"])),
                    "task_name": "collector_heartbeat",
                    "collector_id": row["collector_id"],
                    "status": "warning",
                    "message": row["last_error"],
                }
            )
    except SQLAlchemyError:
        pass
    entries.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    return {"items": entries[:size], "count": len(entries[:size]), "read_only": True}


def _scalar_dt(db: Session, sql: str, params: dict[str, Any] | None = None) -> datetime | None:
    try:
        return _parse_dt(db.execute(text(sql), params or {}).scalar())
    except SQLAlchemyError:
        return None


def _scalar_int(db: Session, sql: str, params: dict[str, Any] | None = None) -> int:
    try:
        return _int(db.execute(text(sql), params or {}).scalar())
    except SQLAlchemyError:
        return 0


def get_data_freshness(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """Phân biệt ngoài phiên / ngày nghỉ / thiếu dữ liệu + thời điểm cập nhật gần nhất."""
    settings = get_settings()
    stamp = (now or collector.utcnow_naive()).replace(tzinfo=None)
    calendar = MarketCalendar.from_settings()
    vn_now = collector._vn_datetime(stamp)
    market_open = calendar.is_market_open(stamp.replace(tzinfo=timezone.utc))
    trading_day = calendar.is_trading_day(vn_now.date())
    if market_open:
        market_status = "market_open"
    elif trading_day:
        market_status = "outside_session"
    else:
        market_status = "market_closed"
    latest_price_update = _scalar_dt(db, "SELECT MAX(price_updated_at) FROM stocks")
    latest_price_fetched = _scalar_dt(db, "SELECT MAX(price_fetched_at) FROM stocks")
    latest_price_source = _scalar_dt(db, "SELECT MAX(price_source_at) FROM stocks")
    latest_price_bar = _scalar_dt(db, "SELECT MAX(trading_date) FROM stock_prices")
    latest_news = _scalar_dt(db, "SELECT MAX(created_at) FROM news")
    latest_news_published = _scalar_dt(db, "SELECT MAX(published_at) FROM news")
    latest_financial = _scalar_dt(db, "SELECT MAX(updated_at) FROM stock_financials")
    latest_metric = _scalar_dt(db, "SELECT MAX(data_time) FROM stock_financial_metrics")
    latest_valuation = _scalar_dt(db, "SELECT MAX(updated_at) FROM stock_valuations")
    latest_result = _scalar_dt(db, "SELECT MAX(created_at) FROM collector_sync_results")
    price_age_minutes = (
        int(max(0.0, (stamp - latest_price_update).total_seconds()) / 60)
        if latest_price_update
        else None
    )
    stale_cutoff = stamp - timedelta(days=int(settings.ADMIN_DATA_STALE_PRICE_DAYS))
    stocks_total = _scalar_int(db, "SELECT COUNT(*) FROM stocks")
    stocks_with_price = _scalar_int(
        db, "SELECT COUNT(*) FROM stocks WHERE current_price IS NOT NULL"
    )
    stocks_stale_price = _scalar_int(
        db,
        "SELECT COUNT(*) FROM stocks WHERE price_updated_at IS NOT NULL "
        "AND price_updated_at < :cutoff",
        {"cutoff": stale_cutoff},
    )
    missing_financials = _scalar_int(
        db,
        "SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS "
        "(SELECT 1 FROM stock_financials f WHERE f.stock_id = s.id)",
    )
    missing_metrics = _scalar_int(
        db,
        "SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS "
        "(SELECT 1 FROM stock_financial_metrics m WHERE m.symbol = s.symbol)",
    )
    missing_valuations = _scalar_int(
        db,
        "SELECT COUNT(*) FROM stocks s WHERE NOT EXISTS "
        "(SELECT 1 FROM stock_valuations v WHERE v.stock_id = s.id)",
    )
    candidates = [
        value
        for value in (latest_price_update, latest_news, latest_result)
        if value is not None
    ]
    latest_data_update = max(candidates) if candidates else None

    issues: list[dict[str, Any]] = []
    if market_open:
        threshold = max(15, int(settings.COLLECTOR_PRICES_INTERVAL_MINUTES) * 3 or 15)
        if price_age_minutes is None or price_age_minutes > threshold:
            issues.append(
                {
                    "code": "missing_data",
                    "severity": "warning",
                    "message": "Trong phiên nhưng dữ liệu giá chưa được cập nhật",
                    "price_age_minutes": price_age_minutes,
                }
            )
    if latest_price_update is None:
        issues.append(
            {
                "code": "no_price_data",
                "severity": "warning",
                "message": "Chưa có dữ liệu giá từ collector",
            }
        )
    elif stocks_stale_price and market_status != "market_open":
        issues.append(
            {
                "code": "stale_prices",
                "severity": "info",
                "message": (
                    f"{stocks_stale_price} mã có giá cũ hơn ngưỡng "
                    f"{settings.ADMIN_DATA_STALE_PRICE_DAYS} ngày"
                ),
                "stocks": stocks_stale_price,
            }
        )
    for code, label, count in (
        ("missing_financials", "báo cáo tài chính", missing_financials),
        ("missing_metrics", "chỉ số tài chính", missing_metrics),
        ("missing_valuations", "dữ liệu định giá", missing_valuations),
    ):
        if count:
            issues.append(
                {
                    "code": code,
                    "severity": "info",
                    "message": f"{count} mã chưa có {label}",
                    "stocks": count,
                }
            )
    state_label = {
        "market_open": "Trong phiên giao dịch",
        "outside_session": "Ngoài phiên giao dịch",
        "market_closed": "Ngày nghỉ / không giao dịch",
    }[market_status]
    return {
        "market_status": market_status,
        "market_status_label": state_label,
        "is_trading_day": trading_day,
        "latest_data_update": _iso(latest_data_update),
        "latest_price_update": _iso(latest_price_update),
        "latest_price_source": _iso(latest_price_source),
        "latest_price_fetched": _iso(latest_price_fetched),
        "latest_price_bar_date": _iso(latest_price_bar),
        "latest_news_update": _iso(latest_news),
        "latest_news_published": _iso(latest_news_published),
        "latest_financial_update": _iso(latest_financial),
        "latest_metric_data_time": _iso(latest_metric),
        "latest_valuation_update": _iso(latest_valuation),
        "latest_collector_result": _iso(latest_result),
        "price_age_minutes": price_age_minutes,
        "stocks_total": stocks_total,
        "stocks_with_price": stocks_with_price,
        "stocks_stale_price": stocks_stale_price,
        "stocks_missing_financials": missing_financials,
        "stocks_missing_metrics": missing_metrics,
        "stocks_missing_valuations": missing_valuations,
        "issues": issues,
        "read_only": True,
    }


_TASK_META: dict[str, dict[str, str]] = {
    "prices": {
        "label": "Giá realtime",
        "description": "Giá khớp/tham chiếu theo mã, kèm thời điểm nguồn CafeF (ThoiGian).",
        "source": "CafeF PriceRealTimeHeader.ashx",
    },
    "news": {
        "label": "Tin tức & tài liệu",
        "description": "Tin theo mã (6 NewsType) + nội dung chi tiết + tệp đính kèm.",
        "source": "CafeF News.ashx + trang bài viết",
    },
    "events": {
        "label": "Lịch sự kiện",
        "description": "Sự kiện doanh nghiệp (cổ tức, ĐHCĐ, niêm yết...).",
        "source": "CafeF LichSuKien.ashx",
    },
    "company_profile": {
        "label": "Hồ sơ doanh nghiệp",
        "description": "Website, logo, mô tả doanh nghiệp.",
        "source": "CafeF CompanyIntro.ashx",
    },
    "financial_indicators": {
        "label": "Chỉ số tài chính",
        "description": "Chỉ tiêu tài chính theo quý/năm (EPS, ROE, BVPS...).",
        "source": "CafeF apiweb FinancialIndicators",
    },
}

#: Nguồn **chưa hỗ trợ** trên collector (báo cáo rõ lý do — không tạo dữ liệu giả).
UNSUPPORTED_TASKS: list[dict[str, str]] = [
    {
        "task_name": "price_history",
        "label": "Lịch sử giá (OHLCV)",
        "reason": (
            "Nguồn trong dự án dùng vnstock/VCI (pandas) — không phù hợp VPS collector "
            "512MB/1 vCPU; tiếp tục chạy trên API chính."
        ),
    },
    {
        "task_name": "financial_reports",
        "label": "Báo cáo tài chính đầy đủ (BCTC)",
        "reason": (
            "Logic ghi raw cache/template/report values hiện chạy trên API chính; "
            "chưa chuyển trong ADMIN05B (cần đối chiếu schema production)."
        ),
    },
    {
        "task_name": "valuation",
        "label": "Định giá (P/E, P/B, P/S)",
        "reason": (
            "Hiện tính từ vnstock Fundamental.ratio trên API chính; chưa có endpoint "
            "nhẹ phù hợp cho collector."
        ),
    },
    {
        "task_name": "foreign_trading",
        "label": "Giao dịch nước ngoài",
        "reason": (
            "Dự án chưa có nguồn công khai nhẹ cho khối ngoại (hiện chỉ có price_board "
            "qua vnstock trên API chính)."
        ),
    },
    {
        "task_name": "shareholders_management",
        "label": "Cổ đông & ban lãnh đạo",
        "reason": "Dự án chưa có script/bảng dữ liệu cổ đông và ban lãnh đạo.",
    },
]


def get_sync_tasks(db: Session) -> dict[str, Any]:
    """Danh sách tác vụ được phép + lịch hiện hành + thống kê gần nhất."""
    schedules = collector.get_task_schedules(db)
    tasks: list[dict[str, Any]] = []
    for name in collector.SUPPORTED_JOB_TYPES:
        schedule = schedules.get(name, {})
        meta = _TASK_META.get(name, {})
        last_job = None
        try:
            row = (
                db.execute(
                    text(
                        "SELECT id, status, created_at, finished_at FROM collector_jobs "
                        "WHERE job_type = :jt ORDER BY id DESC LIMIT 1"
                    ),
                    {"jt": name},
                )
                .mappings()
                .first()
            )
            if row:
                last_job = {
                    "id": _int(row["id"]),
                    "status": row["status"],
                    "created_at": _iso(_parse_dt(row["created_at"])),
                    "finished_at": _iso(_parse_dt(row["finished_at"])),
                }
        except SQLAlchemyError:
            last_job = None
        last_success = _scalar_dt(
            db,
            "SELECT MAX(created_at) FROM collector_sync_results "
            "WHERE job_type = :jt AND status IN ('success', 'partial')",
            {"jt": name},
        )
        active = _scalar_int(
            db,
            "SELECT COUNT(*) FROM collector_jobs WHERE job_type = :jt "
            "AND status IN ('queued', 'leased')",
            {"jt": name},
        )
        tasks.append(
            {
                "task_name": name,
                "label": meta.get("label", name),
                "description": meta.get("description"),
                "source": meta.get("source"),
                "supported": True,
                "enabled": bool(schedule.get("enabled")),
                "interval_minutes": int(schedule.get("interval_minutes") or 0),
                "priority": int(schedule.get("priority") or 100),
                "window_start": schedule.get("window_start"),
                "window_end": schedule.get("window_end"),
                "business_days_only": bool(schedule.get("business_days_only")),
                "symbol_limit": schedule.get("symbol_limit"),
                "batch_size": schedule.get("batch_size"),
                "active_jobs": active,
                "last_job": last_job,
                "last_success_at": _iso(last_success),
            }
        )
    tasks.sort(key=lambda item: (item["priority"], item["task_name"]))
    return {
        "tasks": tasks,
        "allowed_tasks": list(collector.SUPPORTED_JOB_TYPES),
        "unsupported_tasks": UNSUPPORTED_TASKS,
        "read_only": True,
    }


def get_sync_overview(
    db: Session, *, now: datetime | None = None
) -> dict[str, Any]:
    """Tổng quan Trung tâm đồng bộ: API server + Collector + tác vụ + hàng đợi."""
    stamp = (now or collector.utcnow_naive()).replace(tzinfo=None)
    settings = get_settings()

    def build() -> dict[str, Any]:
        collectors = _collectors_with_heartbeat(db, now=stamp)
        counts = {status: 0 for status in collector.JOB_STATUS_VALUES}
        try:
            for row in db.execute(
                text(
                    "SELECT status, COUNT(*) AS total FROM collector_jobs GROUP BY status"
                )
            ).mappings().all():
                key = str(row["status"])
                if key in counts:
                    counts[key] = _int(row["total"])
        except SQLAlchemyError:
            pass
        return {
            "generated_at": _iso(stamp),
            "api_server": {
                "status": "ok",
                "collector_api_enabled": bool(settings.COLLECTOR_API_ENABLED),
                "time": _iso(stamp),
            },
            "collectors": collectors,
            "online_count": sum(1 for item in collectors if item["online"]),
            "total_count": len(collectors),
            "tasks": get_sync_tasks(db)["tasks"],
            "supported_tasks": list(collector.SUPPORTED_JOB_TYPES),
            "unsupported_tasks": UNSUPPORTED_TASKS,
            "jobs_summary": {
                "by_status": counts,
                "total": sum(counts.values()),
                "active": counts.get("queued", 0) + counts.get("leased", 0),
            },
            "recent_jobs": list_sync_jobs(db, page=1, page_size=10)["items"],
            "recent_errors": get_sync_errors(db, limit=10)["items"],
            "notify_queue": get_sync_notify_queue(db, limit=10),
            "outbox": get_sync_outbox(db),
            "data_freshness": get_data_freshness(db, now=stamp),
            "read_only": True,
        }

    key = f"overview:{id(db.get_bind())}"
    return _cached_overview(key, build)


def update_task_schedule(
    db: Session,
    *,
    admin: User,
    task_name: str,
    payload: dict[str, Any],
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Bật/tắt + chỉnh lịch/ưu tiên/khung giờ cho 1 tác vụ (audit cùng transaction)."""
    if task_name not in collector.SUPPORTED_JOB_TYPES:
        raise AdminActionError(422, "Tác vụ không được hỗ trợ")
    schedule = collector.get_task_schedules(db)[task_name]
    enabled = bool(payload.get("enabled", schedule["enabled"]))
    try:
        interval = int(payload.get("interval_minutes", schedule["interval_minutes"]))
        priority = int(payload.get("priority", schedule["priority"]))
    except (TypeError, ValueError):
        raise AdminActionError(422, "interval_minutes/priority phải là số nguyên") from None
    if interval < 0 or interval > 10080:
        raise AdminActionError(422, "interval_minutes phải trong khoảng 0..10080")
    if enabled and interval <= 0:
        raise AdminActionError(422, "Tác vụ đang bật phải có interval_minutes >= 1")
    if priority < 1 or priority > 1000:
        raise AdminActionError(422, "priority phải trong khoảng 1..1000")
    window_start = payload.get("window_start", schedule.get("window_start"))
    window_end = payload.get("window_end", schedule.get("window_end"))
    window_start = str(window_start).strip() if window_start else None
    window_end = str(window_end).strip() if window_end else None
    for value in (window_start, window_end):
        if value is not None and not _HHMM_RE.match(value):
            raise AdminActionError(422, "Khung giờ phải có dạng HH:MM (00:00–23:59)")
    if (window_start is None) != (window_end is None):
        raise AdminActionError(422, "Cần nhập đủ cả window_start và window_end")
    business_days_only = bool(
        payload.get("business_days_only", schedule.get("business_days_only"))
    )
    symbol_limit = payload.get("symbol_limit", schedule.get("symbol_limit"))
    if symbol_limit is not None:
        try:
            symbol_limit = int(symbol_limit)
        except (TypeError, ValueError):
            raise AdminActionError(422, "symbol_limit phải là số nguyên") from None
        if symbol_limit < 1 or symbol_limit > 2000:
            raise AdminActionError(422, "symbol_limit phải trong khoảng 1..2000")
    batch_size = payload.get("batch_size", schedule.get("batch_size"))
    if batch_size is not None:
        try:
            batch_size = int(batch_size)
        except (TypeError, ValueError):
            raise AdminActionError(422, "batch_size phải là số nguyên") from None
        if batch_size < 1 or batch_size > 5000:
            raise AdminActionError(422, "batch_size phải trong khoảng 1..5000")
    before = {
        "enabled": bool(schedule.get("enabled")),
        "interval_minutes": int(schedule.get("interval_minutes") or 0),
        "priority": int(schedule.get("priority") or 100),
        "window_start": schedule.get("window_start"),
        "window_end": schedule.get("window_end"),
        "business_days_only": bool(schedule.get("business_days_only")),
        "symbol_limit": schedule.get("symbol_limit"),
        "batch_size": schedule.get("batch_size"),
    }
    with audited_transaction(db):
        updated = collector.upsert_task_schedule(
            db,
            task_name=task_name,
            enabled=enabled,
            interval_minutes=interval,
            priority=priority,
            window_start=window_start,
            window_end=window_end,
            business_days_only=business_days_only,
            symbol_limit=symbol_limit,
            batch_size=batch_size,
            updated_by=getattr(admin, "username", None),
            commit=False,
        )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_SYNC_SCHEDULE_UPDATE,
            target_username=f"sync_task:{task_name}",
            metadata={"task_name": task_name, "before": before, "after": updated},
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    clear_overview_cache()
    return {"ok": True, "task": updated}


def _normalize_symbols(values: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for raw in values or []:
        symbol = str(raw or "").strip().upper()
        if not symbol:
            continue
        if not _SYMBOL_RE.match(symbol):
            raise AdminActionError(422, f"Mã cổ phiếu không hợp lệ: {symbol[:12]}")
        if symbol not in cleaned:
            cleaned.append(symbol)
    if not cleaned:
        raise AdminActionError(422, "Danh sách mã không được trống")
    if len(cleaned) > 2000:
        raise AdminActionError(422, "Quá nhiều mã trong một yêu cầu")
    return cleaned


def trigger_sync(
    db: Session,
    *,
    admin: User,
    job_type: str,
    scope: str = "all",
    symbols: list[str] | None = None,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Tạo yêu cầu đồng bộ ngay (tất cả mã hoặc mã cụ thể) — audit cùng transaction."""
    if job_type not in collector.SUPPORTED_JOB_TYPES:
        raise AdminActionError(422, "Tác vụ không được hỗ trợ")
    if scope not in {"all", "symbols"}:
        raise AdminActionError(422, "scope phải là 'all' hoặc 'symbols'")
    settings = get_settings()
    schedule = collector.get_task_schedules(db)[job_type]
    if scope == "symbols":
        requested = _normalize_symbols(symbols)
        placeholders = ", ".join(f":s{index}" for index in range(len(requested)))
        params = {f"s{index}": value for index, value in enumerate(requested)}
        try:
            existing = {
                str(row[0]).strip().upper()
                for row in db.execute(
                    text(f"SELECT symbol FROM stocks WHERE symbol IN ({placeholders})"),
                    params,
                ).all()
            }
        except SQLAlchemyError:
            existing = set(requested)
        unknown = [symbol for symbol in requested if symbol not in existing]
        if unknown:
            raise AdminActionError(
                422, f"Mã không tồn tại trong hệ thống: {', '.join(unknown[:10])}"
            )
        target_symbols = requested
    else:
        target_symbols = collector._active_symbols_all(db)  # noqa: SLF001
        if not target_symbols:
            raise AdminActionError(422, "Chưa có mã cổ phiếu nào trong hệ thống")
    limit = max(1, int(schedule.get("symbol_limit") or 50))
    chunk_size = max(1, min(limit, len(target_symbols)))
    batch = int(schedule.get("batch_size") or settings.outbox_batch_size)
    priority = int(schedule.get("priority") or 100)
    job_ids: list[int] = []
    with audited_transaction(db):
        stamp = collector.utcnow_naive()
        total = len(target_symbols)
        for index in range(0, total, chunk_size):
            chunk = target_symbols[index : index + chunk_size]
            payload: dict[str, Any] = {
                "symbols": chunk,
                "chunk_index": index // chunk_size,
                "total_symbols": total,
            }
            if job_type == collector.JOB_TYPE_NEWS:
                payload.update(
                    {
                        "pages": settings.COLLECTOR_NEWS_PAGES,
                        "page_size": settings.COLLECTOR_NEWS_PAGE_SIZE,
                        "max_items": batch,
                    }
                )
            created = collector.create_job(
                db, job_type, payload=payload, priority=priority, now=stamp
            )
            if created.get("job_id"):
                job_ids.append(int(created["job_id"]))
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_SYNC_RUN,
            target_username=f"sync:{job_type}",
            metadata={
                "job_type": job_type,
                "scope": scope,
                "symbols_requested": total,
                "scope_symbols": (symbols or [])[:20] if scope == "symbols" else None,
                "jobs_created": len(job_ids),
                "job_ids": job_ids[:50],
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    clear_overview_cache()
    return {
        "ok": True,
        "job_type": job_type,
        "scope": scope,
        "symbols": total,
        "jobs_created": len(job_ids),
        "job_ids": job_ids,
        "priority": priority,
    }


def cancel_sync_job(
    db: Session,
    *,
    admin: User,
    job_id: int,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Hủy job an toàn: queued ⇒ cancelled ngay; leased ⇒ đặt cờ để collector dừng."""
    row = (
        db.execute(
            text("SELECT id, job_type, status FROM collector_jobs WHERE id = :id"),
            {"id": int(job_id)},
        )
        .mappings()
        .first()
    )
    if not row:
        raise AdminActionError(404, "Job không tồn tại")
    previous_status = str(row["status"])
    if previous_status in collector.TERMINAL_JOB_STATUSES:
        raise AdminActionError(409, "Job đã kết thúc, không thể hủy")
    with audited_transaction(db):
        stamp = collector.utcnow_naive()
        if previous_status == collector.JOB_STATUS_QUEUED:
            db.execute(
                text(
                    "UPDATE collector_jobs SET status = :cancelled, "
                    "cancel_requested = 1, finished_at = :now, updated_at = :now, "
                    "result = :result WHERE id = :id"
                ),
                {
                    "cancelled": collector.JOB_STATUS_CANCELLED,
                    "now": stamp,
                    "result": '{"status": "cancelled", "message": "cancelled_by_admin"}',
                    "id": int(job_id),
                },
            )
            new_status = collector.JOB_STATUS_CANCELLED
        else:
            db.execute(
                text(
                    "UPDATE collector_jobs SET cancel_requested = 1, "
                    "updated_at = :now WHERE id = :id"
                ),
                {"now": stamp, "id": int(job_id)},
            )
            new_status = collector.JOB_STATUS_LEASED
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_SYNC_JOB_CANCEL,
            target_username=f"collector_job:{int(job_id)}",
            metadata={
                "job_id": int(job_id),
                "job_type": row["job_type"],
                "previous_status": previous_status,
                "new_status": new_status,
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    clear_overview_cache()
    return {
        "ok": True,
        "job_id": int(job_id),
        "status": new_status,
        "cancel_requested": new_status != collector.JOB_STATUS_CANCELLED,
    }


def retry_sync_job(
    db: Session,
    *,
    admin: User,
    job_id: int,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Retry job thất bại/hủy/partial: đưa về hàng đợi với attempts mới."""
    settings = get_settings()
    row = (
        db.execute(
            text(
                "SELECT id, job_type, status FROM collector_jobs WHERE id = :id"
            ),
            {"id": int(job_id)},
        )
        .mappings()
        .first()
    )
    if not row:
        raise AdminActionError(404, "Job không tồn tại")
    previous_status = str(row["status"])
    if previous_status == collector.JOB_STATUS_DONE:
        raise AdminActionError(409, "Job đã thành công, không cần retry")
    if previous_status in {collector.JOB_STATUS_QUEUED, collector.JOB_STATUS_LEASED}:
        raise AdminActionError(409, "Job đang chờ/đang chạy, không cần retry")
    with audited_transaction(db):
        stamp = collector.utcnow_naive()
        db.execute(
            text(
                "UPDATE collector_jobs SET status = :queued, attempts = 0, "
                "max_attempts = :max_attempts, collector_id = NULL, "
                "lease_token = NULL, lease_expires_at = NULL, cancel_requested = 0, "
                "started_at = NULL, finished_at = NULL, progress_current = 0, "
                "progress_total = 0, progress_message = NULL, "
                "progress_updated_at = NULL, result = NULL, updated_at = :now "
                "WHERE id = :id"
            ),
            {
                "queued": collector.JOB_STATUS_QUEUED,
                "max_attempts": settings.COLLECTOR_JOB_MAX_ATTEMPTS,
                "now": stamp,
                "id": int(job_id),
            },
        )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_SYNC_JOB_RETRY,
            target_username=f"collector_job:{int(job_id)}",
            metadata={
                "job_id": int(job_id),
                "job_type": row["job_type"],
                "previous_status": previous_status,
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    clear_overview_cache()
    return {
        "ok": True,
        "job_id": int(job_id),
        "status": collector.JOB_STATUS_QUEUED,
        "previous_status": previous_status,
    }


__all__ = [
    "UNSUPPORTED_TASKS",
    "cancel_sync_job",
    "clear_overview_cache",
    "get_data_freshness",
    "get_heartbeat_series",
    "get_sync_collectors",
    "get_sync_errors",
    "get_sync_job_detail",
    "get_sync_notify_queue",
    "get_sync_outbox",
    "get_sync_overview",
    "get_sync_tasks",
    "list_sync_jobs",
    "retry_sync_job",
    "trigger_sync",
    "update_task_schedule",
]

