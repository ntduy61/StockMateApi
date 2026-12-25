"""Sync Job Engine — hàng đợi tác vụ đồng bộ bền vững trong DB (ADMIN05B.3).

Luồng: Admin → FastAPI (tạo job PENDING, trả nhanh) → Sync Worker (atomic claim,
lease + heartbeat) → Data Provider Adapter → DB → Job Result.

Bảo đảm chính:
- **Claim nguyên tử** bằng ``UPDATE ... WHERE id = :id AND status = 'PENDING'``
  (kèm ``GET_LOCK`` trên MariaDB) ⇒ 2 worker không bao giờ nhận cùng một job.
- **Chống trùng**: cột ``active_dedupe_key`` UNIQUE (chỉ set khi job còn hoạt
  động, NULL khi kết thúc) ⇒ không có 2 job cùng loại + cùng phạm vi.
- **Không mất trạng thái khi API restart**: mọi thứ nằm trong MariaDB.
- **Phát hiện worker chết**: lease/heartbeat quá hạn ⇒ phục hồi có giới hạn
  (``SYNC_JOB_RECOVERY_MAX_RETRIES``) rồi chuyển ``INTERRUPTED``.
- **Không giữ transaction DB** trong lúc gọi nguồn ngoài: mỗi cập nhật tiến độ
  là một transaction ngắn (xem ``sync_engine``).
"""

from __future__ import annotations

import hashlib
import logging
import math
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any, Iterator

from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.models import User
from app.services import data_sync_catalog as catalog
from app.services import data_sources
from app.services.admin_audit import (
    ACTION_SYNC_JOB_CANCEL,
    ACTION_SYNC_JOB_CREATE,
    ACTION_SYNC_JOB_RETRY,
    ACTION_SYNC_JOB_RETRY_FAILED,
    record_admin_audit,
)
from app.services.admin_common import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    AdminActionError,
    audited_transaction,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.data_sync_common import (
    dump_json,
    parse_dt,
    parse_json_dict,
    table_columns,
    table_exists,
    to_float,
    to_int,
    utcnow,
)

logger = logging.getLogger(__name__)

#: Giới hạn số mã cho phạm vi "toàn bộ thị trường" (chống payload khổng lồ).
MAX_SCOPE_SYMBOLS = 5000

#: Tên cron hiện có (``sync_logs.task_name``) có thể xung đột với từng loại job.
CRON_CONFLICT_TASKS: dict[str, tuple[str, ...]] = {
    "stock_list": ("sync_stocks",),
    "prices": ("sync_prices",),
    "price_history": ("sync_stocks",),
    "valuation": ("sync_stocks",),
    "company_profile": ("sync_info",),
    "events": ("sync_stock_events",),
    "financial_indicators": ("sync_financial",),
    "financial_reports": ("sync_financial",),
    "news": ("sync_news", "sync_news_watchlist"),
}

_CLAIM_THREAD_LOCK = threading.Lock()

_JOB_COLUMNS = (
    "id, job_type, source_code, status, scope_type, scope_value, params, priority, "
    "created_by, created_by_username, schedule_id, parent_job_id, total_items, "
    "processed_items, success_items, failed_items, skipped_items, records_updated, "
    "progress_percent, retry_count, max_retries, worker_id, lease_expires_at, "
    "heartbeat_at, cancel_requested, error_message, created_at, started_at, "
    "finished_at, updated_at"
)


def _job_columns(db: Session) -> str:
    """Danh sách cột đọc được — thêm cột mới (migration 0008) nếu đã tồn tại.

    Giữ tương thích khi DB mới chạy tới 0007 (API báo 503 thay vì lỗi SQL).
    """
    if "progress_message" in table_columns(db, "sync_jobs"):
        return _JOB_COLUMNS.replace(
            "progress_percent,", "progress_percent, progress_message,", 1
        )
    return _JOB_COLUMNS



def _iso(value: Any) -> str | None:
    parsed = parse_dt(value)
    if parsed is None:
        return None
    return parsed.replace(microsecond=0).isoformat() + "Z"


def serialize_job(row: dict[str, Any], *, include_params: bool = True) -> dict[str, Any]:
    started = parse_dt(row.get("started_at"))
    finished = parse_dt(row.get("finished_at"))
    duration = None
    if started and finished:
        duration = max(0.0, (finished - started).total_seconds())
    total = to_int(row.get("total_items"))
    processed = to_int(row.get("processed_items"))
    percent = to_float(row.get("progress_percent"))
    if percent is None:
        percent = round(processed / total * 100, 2) if total > 0 else 0.0
    payload: dict[str, Any] = {
        "id": int(row["id"]),
        "job_type": row["job_type"],
        "job_label": catalog.job_type_label(str(row["job_type"])),
        "source_code": row["source_code"],
        "status": row["status"],
        "scope_type": row["scope_type"],
        "scope_value": row.get("scope_value"),
        "priority": to_int(row.get("priority"), 100),
        "created_by": row.get("created_by"),
        "created_by_username": row.get("created_by_username"),
        "schedule_id": row.get("schedule_id"),
        "parent_job_id": row.get("parent_job_id"),
        "total_items": total,
        "processed_items": processed,
        "success_items": to_int(row.get("success_items")),
        "failed_items": to_int(row.get("failed_items")),
        "skipped_items": to_int(row.get("skipped_items")),
        "records_updated": to_int(row.get("records_updated")),
        "progress_percent": float(percent or 0),
        "progress_message": row.get("progress_message"),
        "retry_count": to_int(row.get("retry_count")),
        "max_retries": to_int(row.get("max_retries")),
        "worker_id": row.get("worker_id"),
        "cancel_requested": bool(to_int(row.get("cancel_requested"))),
        "error_message": row.get("error_message"),
        "created_at": _iso(row.get("created_at")),
        "started_at": _iso(row.get("started_at")),
        "finished_at": _iso(row.get("finished_at")),
        "heartbeat_at": _iso(row.get("heartbeat_at")),
        "lease_expires_at": _iso(row.get("lease_expires_at")),
        "duration_seconds": round(duration, 2) if duration is not None else None,
    }
    if include_params:
        payload["params"] = parse_json_dict(row.get("params"))
    return payload


def _fetch_job(db: Session, job_id: int) -> dict[str, Any] | None:
    row = db.execute(
        text(f"SELECT {_job_columns(db)} FROM sync_jobs WHERE id = :id"),
        {"id": int(job_id)},
    ).mappings().first()
    return dict(row) if row else None


def _require_job(db: Session, job_id: int) -> dict[str, Any]:
    job = _fetch_job(db, job_id)
    if job is None:
        raise AdminActionError(404, "Không tìm thấy tác vụ đồng bộ.")
    return job

ALLOWED_OPTION_KEYS = {
    "only_new",
    "force_resync",
    "delay_ms",
    "retries",
    "timeout_seconds",
    "priority",
    "pages",
    "page_size",
    "from_date",
    "to_date",
}


def validate_options(job_type: str, payload: dict[str, Any] | None) -> dict[str, Any]:
    """Validate tùy chọn đồng bộ tại backend (không tin dữ liệu từ frontend)."""
    settings = get_settings()
    raw = dict(payload or {})
    unknown = set(raw) - ALLOWED_OPTION_KEYS
    if unknown:
        raise ValueError("Tùy chọn đồng bộ không hợp lệ: " + ", ".join(sorted(unknown)))

    only_new = bool(raw.get("only_new", True))
    force_resync = bool(raw.get("force_resync", False))
    if only_new and force_resync:
        raise ValueError(
            "Không thể chọn đồng thời “Chỉ cập nhật dữ liệu mới” và “Đồng bộ lại dữ liệu”."
        )
    if force_resync:
        if not catalog.supports_force_resync(job_type):
            raise ValueError(
                f"Loại dữ liệu “{catalog.job_type_label(job_type)}” không hỗ trợ "
                "“Đồng bộ lại dữ liệu” (dataset chạy theo script hiện có). "
                "Bỏ chọn force_resync hoặc chọn “Chỉ cập nhật dữ liệu mới”."
            )
        only_new = False

    def _bounded_int(name: str, default: int, low: int, high: int) -> int:
        value = raw.get(name)
        if value is None:
            return default
        if isinstance(value, bool):
            raise ValueError(f"Tùy chọn {name} phải là số nguyên.")
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"Tùy chọn {name} phải là số nguyên.") from None
        if number < low or number > high:
            raise ValueError(f"Tùy chọn {name} phải trong khoảng {low}..{high}.")
        return number

    delay_ms = _bounded_int(
        "delay_ms", int(settings.SYNC_DEFAULT_DELAY_MS), catalog.MIN_DELAY_MS, catalog.MAX_DELAY_MS
    )
    retries = _bounded_int(
        "retries", int(settings.SYNC_JOB_MAX_RETRIES), catalog.MIN_RETRIES, catalog.MAX_RETRIES
    )
    timeout_seconds = _bounded_int(
        "timeout_seconds",
        int(settings.SYNC_JOB_TIMEOUT_SECONDS),
        catalog.MIN_TIMEOUT_SECONDS,
        catalog.MAX_TIMEOUT_SECONDS,
    )
    priority = _bounded_int("priority", 100, catalog.MIN_PRIORITY, catalog.MAX_PRIORITY)

    pages = raw.get("pages")
    page_size = raw.get("page_size")
    if (pages is not None or page_size is not None) and job_type != "news":
        raise ValueError("Chỉ loại dữ liệu “Tin tức” hỗ trợ tùy chọn pages/page_size.")
    options: dict[str, Any] = {
        "only_new": only_new,
        "force_resync": force_resync,
        "delay_ms": delay_ms,
        "retries": retries,
        "timeout_seconds": timeout_seconds,
        "priority": priority,
    }
    if pages is not None:
        options["pages"] = _bounded_int("pages", 1, 1, 5)
    if page_size is not None:
        options["page_size"] = _bounded_int("page_size", 10, 1, 50)

    if raw.get("from_date") or raw.get("to_date"):
        # Chưa loại dữ liệu nào hiện hỗ trợ khoảng thời gian (không tạo tác vụ giả).
        raise ValueError(
            "Loại dữ liệu này không hỗ trợ đồng bộ theo khoảng thời gian. "
            "Để trống from_date/to_date."
        )
    return options

def _check_cron_conflict(db: Session, job_type: str) -> str | None:
    """Trả tên cron đang chạy nếu xung đột (dựa trên ``sync_logs`` hiện có)."""
    tasks = CRON_CONFLICT_TASKS.get(job_type) or ()
    if not tasks or not table_exists(db, "sync_logs"):
        return None
    cutoff = utcnow() - timedelta(hours=2)
    params: dict[str, Any] = {"cutoff": cutoff}
    placeholders: list[str] = []
    for index, task in enumerate(tasks):
        key = f"task{index}"
        placeholders.append(f":{key}")
        params[key] = task
    row = db.execute(
        text(
            "SELECT task_name FROM sync_logs "
            f"WHERE task_name IN ({', '.join(placeholders)}) "
            "AND LOWER(status) = 'running' AND finished_at IS NULL "
            "AND started_at >= :cutoff ORDER BY id DESC LIMIT 1"
        ),
        params,
    ).first()
    return str(row[0]) if row else None


def _resolve_scope_symbols(
    db: Session,
    *,
    scope_type: str,
    scope_value: str | None,
    normalized_symbols: list[str],
) -> list[str]:
    """Chuyển phạm vi thành danh sách mã thực tế sẽ xử lý."""
    if scope_type in ("symbol", "symbols"):
        candidates = normalized_symbols or [s for s in str(scope_value or "").split(",") if s]
        if not candidates:
            raise AdminActionError(422, "Danh sách mã chứng khoán không được để trống.")
        rows = db.execute(
            text(
                "SELECT UPPER(symbol) AS symbol FROM stocks WHERE UPPER(symbol) IN :syms"
            ).bindparams(bindparam("syms", expanding=True)),
            {"syms": candidates},
        ).all()
        existing = {str(r[0]) for r in rows if r and r[0]}
        missing = [s for s in candidates if s not in existing]
        if missing:
            raise AdminActionError(
                422, "Mã chưa có trong bảng stocks: " + ", ".join(missing[:10])
            )
        return candidates
    if scope_type == "exchange":
        rows = db.execute(
            text(
                "SELECT UPPER(symbol) FROM stocks WHERE UPPER(exchange) = :exchange "
                "AND symbol IS NOT NULL AND TRIM(symbol) <> '' ORDER BY symbol"
            ),
            {"exchange": str(scope_value or "").upper()},
        ).all()
        symbols = [str(r[0]) for r in rows if r and r[0]]
        if not symbols:
            raise AdminActionError(422, "Sàn giao dịch không có mã nào để đồng bộ.")
        return symbols
    rows = db.execute(
        text(
            "SELECT UPPER(symbol) FROM stocks WHERE symbol IS NOT NULL "
            "AND TRIM(symbol) <> '' ORDER BY id"
        )
    ).all()
    symbols = [str(r[0]) for r in rows if r and r[0]]
    if not symbols:
        raise AdminActionError(422, "Không có mã chứng khoán nào để đồng bộ.")
    if len(symbols) > MAX_SCOPE_SYMBOLS:
        raise AdminActionError(
            422,
            f"Vượt quá {MAX_SCOPE_SYMBOLS} mã — hãy đồng bộ theo sàn hoặc theo danh sách.",
        )
    return symbols


def _dedupe_key(job_type: str, scope_type: str, scope_value: str | None) -> str:
    raw = f"{job_type}:{scope_type}:{scope_value or ''}"
    if len(raw) <= 180:
        return raw
    digest = hashlib.sha1((scope_value or "").encode("utf-8")).hexdigest()
    return f"{job_type}:{scope_type}:{digest}"


def find_active_overlap(
    db: Session,
    job_type: str,
    items: list[str],
    granularity: str,
    *,
    exclude_job_id: int | None = None,
) -> dict[str, Any] | None:
    """Tìm job đang chờ/chạy trùng phạm vi **một phần** (ADMIN05C).

    Ví dụ trước đây: job ``prices`` toàn thị trường và job ``prices`` 1 mã cùng
    chạy ⇒ 2 worker ghi trùng 1 mã. Nay: trùng bất kỳ mã nào (hoặc job dataset
    cùng loại) ⇒ trả job đang hoạt động để API từ chối 409.
    """
    if not table_exists(db, "sync_jobs"):
        return None
    rows = db.execute(
        text(
            "SELECT id, status, scope_type, scope_value, total_items FROM sync_jobs "
            "WHERE job_type = :jt AND status IN ('PENDING', 'RUNNING', 'CANCEL_REQUESTED') "
            "ORDER BY id ASC"
        ),
        {"jt": job_type},
    ).mappings().all()
    if not rows:
        return None
    if granularity in (catalog.GRANULARITY_DATASET, catalog.GRANULARITY_JOB):
        for row in rows:
            if exclude_job_id is not None and int(row["id"]) == int(exclude_job_id):
                continue
            return dict(row)
        return None
    symbol_set = {str(item).upper() for item in items if str(item or "").strip()}
    for row in rows:
        if exclude_job_id is not None and int(row["id"]) == int(exclude_job_id):
            continue
        if str(row.get("scope_type") or "") == "all":
            return dict(row)
        if not symbol_set:
            continue
        overlap = db.execute(
            text(
                "SELECT i.symbol FROM sync_job_items i WHERE i.job_id = :id "
                "AND i.symbol IS NOT NULL AND UPPER(i.symbol) IN :syms LIMIT 1"
            ).bindparams(bindparam("syms", expanding=True)),
            {"id": int(row["id"]), "syms": sorted(symbol_set)},
        ).first()
        if overlap is not None:
            return dict(row)
    return None


def find_collector_queue_overlap(db: Session, job_type: str) -> dict[str, Any] | None:
    """Job trong hàng đợi Collector cũ (``collector_jobs``) cùng loại đang chạy/chờ."""
    if not table_exists(db, "collector_jobs"):
        return None
    row = db.execute(
        text(
            "SELECT id, status FROM collector_jobs WHERE job_type = :jt "
            "AND status IN ('queued', 'leased') ORDER BY id ASC LIMIT 1"
        ),
        {"jt": job_type},
    ).mappings().first()
    return dict(row) if row else None


def _resolve_source(db: Session, job_type: str, source_code: str | None) -> str:
    data_sources.ensure_seeded(db)
    code = str(source_code or "").strip() or catalog.default_source_for(job_type)
    if not code:
        raise AdminActionError(422, "Loại dữ liệu này chưa có nguồn đồng bộ khả dụng.")
    if not catalog.is_implemented_provider(code):
        raise AdminActionError(422, f"Nguồn {code} chưa được tích hợp thực tế.")
    if not catalog.provider_supports(code, job_type):
        raise AdminActionError(
            422, f"Nguồn {code} không hỗ trợ loại dữ liệu {catalog.job_type_label(job_type)}."
        )
    row = db.execute(
        text(
            "SELECT enabled, status FROM data_sources WHERE code = :code"
        ),
        {"code": code},
    ).mappings().first()
    if row is not None and (not to_int(row.get("enabled")) or row.get("status") != "ACTIVE"):
        raise AdminActionError(422, f"Nguồn {code} đang tắt — không thể tạo tác vụ.")
    return code

def create_job(
    db: Session,
    *,
    job_type: str,
    source_code: str | None = None,
    scope_type: str = "all",
    symbols: list[str] | None = None,
    exchange: str | None = None,
    options: dict[str, Any] | None = None,
    admin: User | None = None,
    created_by_username: str | None = None,
    schedule_id: int | None = None,
    parent_job_id: int | None = None,
    item_symbols_override: list[str] | None = None,
    confirm_all: bool = False,
    require_confirmation: bool = True,
    audit_action: str = ACTION_SYNC_JOB_CREATE,
    ip_address: str | None = None,
    check_cron: bool = True,
    dedupe: bool = True,
) -> dict[str, Any]:
    """Tạo job PENDING + danh sách đơn vị (trả về nhanh, không chờ đồng bộ)."""
    meta = catalog.job_meta(job_type)
    if meta is None:
        raise AdminActionError(422, "Loại dữ liệu đồng bộ không hợp lệ.")
    is_internal = bool(meta.get("internal"))
    try:
        scope_type, scope_value, normalized_symbols = catalog.validate_scope(
            job_type, scope_type, symbols=symbols, exchange=exchange
        )
    except ValueError as exc:
        raise AdminActionError(422, str(exc)) from None

    if require_confirmation and scope_type == "all" and not confirm_all:
        raise AdminActionError(
            422,
            "Đồng bộ toàn bộ thị trường cần được xác nhận (confirm_all=true).",
        )
    try:
        clean_options = validate_options(job_type, options)
    except ValueError as exc:
        raise AdminActionError(422, str(exc)) from None

    if is_internal:
        source = "internal"
    else:
        source = _resolve_source(db, job_type, source_code)
    if check_cron and not is_internal:
        conflict = _check_cron_conflict(db, job_type)
        if conflict:
            raise AdminActionError(
                409,
                f"Cron “{conflict}” đang chạy cho loại dữ liệu này. "
                "Vui lòng chờ hoàn tất rồi tạo tác vụ.",
            )

    granularity = meta.get("granularity")
    if granularity in (catalog.GRANULARITY_DATASET, catalog.GRANULARITY_JOB):
        items = ["dataset"]
    elif item_symbols_override is not None:
        cleaned, invalid = catalog.normalize_symbols(item_symbols_override)
        if invalid:
            raise AdminActionError(422, "Mã chứng khoán không hợp lệ: " + ", ".join(invalid[:5]))
        if not cleaned:
            raise AdminActionError(422, "Không có mã nào để retry.")
        items = cleaned
    else:
        items = _resolve_scope_symbols(
            db,
            scope_type=scope_type,
            scope_value=scope_value,
            normalized_symbols=normalized_symbols,
        )
    if len(items) > MAX_SCOPE_SYMBOLS:
        raise AdminActionError(422, f"Tối đa {MAX_SCOPE_SYMBOLS} mã cho một tác vụ.")

    if dedupe:
        overlap = find_active_overlap(db, job_type, items, str(granularity or ""))
        if overlap is not None:
            raise AdminActionError(
                409,
                f"Đã có tác vụ #{overlap['id']} ({overlap['status']}) cùng loại dữ liệu "
                "đang chờ/đang chạy trùng phạm vi. Vui lòng chờ hoàn tất hoặc hủy tác vụ cũ.",
            )
        if not is_internal:
            collector_overlap = find_collector_queue_overlap(db, job_type)
            if collector_overlap is not None:
                raise AdminActionError(
                    409,
                    f"Hàng đợi Collector cũ đang có tác vụ #{collector_overlap['id']} "
                    f"({collector_overlap['status']}) cho loại dữ liệu này. "
                    "Vui lòng chờ hoàn tất rồi tạo tác vụ.",
                )

    settings = get_settings()
    stored_scope_value = scope_value if len(scope_value) <= 255 else scope_value[:250] + "…"
    dedupe_key = _dedupe_key(job_type, scope_type, scope_value) if dedupe else None
    now = utcnow()
    max_retries = int(settings.SYNC_JOB_RECOVERY_MAX_RETRIES)

    try:
        with audited_transaction(db):
            result = db.execute(
                text(
                    "INSERT INTO sync_jobs (job_type, source_code, status, scope_type, "
                    "scope_value, params, active_dedupe_key, priority, created_by, "
                    "created_by_username, schedule_id, parent_job_id, total_items, "
                    "max_retries, created_at, updated_at) VALUES (:job_type, :source_code, "
                    "'PENDING', :scope_type, :scope_value, :params, :dedupe, :priority, "
                    ":created_by, :created_by_username, :schedule_id, :parent_job_id, "
                    ":total_items, :max_retries, :now, :now)"
                ),
                {
                    "job_type": job_type,
                    "source_code": source,
                    "scope_type": scope_type,
                    "scope_value": stored_scope_value,
                    "params": dump_json(clean_options),
                    "dedupe": dedupe_key,
                    "priority": int(clean_options.get("priority") or 100),
                    "created_by": int(admin.id) if admin is not None else None,
                    "created_by_username": created_by_username
                    or (getattr(admin, "username", None) if admin is not None else None),
                    "schedule_id": schedule_id,
                    "parent_job_id": parent_job_id,
                    "total_items": len(items),
                    "max_retries": max_retries,
                    "now": now,
                },
            )
            job_id = int(result.lastrowid)
            is_dataset = granularity in (
                catalog.GRANULARITY_DATASET,
                catalog.GRANULARITY_JOB,
            )
            item_rows = [
                {
                    "job_id": job_id,
                    "item_key": "dataset" if is_dataset else symbol,
                    "symbol": None if is_dataset else symbol,
                    "now": now,
                }
                for symbol in items
            ]
            for offset in range(0, len(item_rows), 500):
                db.execute(
                    text(
                        "INSERT INTO sync_job_items (job_id, item_key, symbol, status, "
                        "attempts, records_updated, created_at, updated_at) VALUES "
                        "(:job_id, :item_key, :symbol, 'PENDING', 0, 0, :now, :now)"
                    ),
                    item_rows[offset : offset + 500],
                )
            if admin is not None:
                record_admin_audit(
                    db,
                    admin=admin,
                    action=audit_action,
                    target_username=f"sync_job:{job_id}",
                    metadata={
                        "job_id": job_id,
                        "job_type": job_type,
                        "source": source,
                        "scope_type": scope_type,
                        "total_items": len(items),
                        "options": clean_options,
                    },
                    ip_address=ip_address,
                    commit=False,
                )
            db.commit()
    except IntegrityError:
        db.rollback()
        raise AdminActionError(
            409,
            "Đã có tác vụ cùng loại dữ liệu và cùng phạm vi đang chờ/đang chạy. "
            "Vui lòng chờ hoàn tất hoặc hủy tác vụ cũ.",
        ) from None
    return get_job_detail(db, job_id)

def _like_pattern(value: str) -> str:
    escaped = str(value).replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


def _item_counts(db: Session, job_id: int) -> dict[str, int]:
    counts = {status: 0 for status in catalog.ITEM_STATUSES}
    rows = db.execute(
        text(
            "SELECT status, COUNT(*) AS total FROM sync_job_items "
            "WHERE job_id = :job_id GROUP BY status"
        ),
        {"job_id": int(job_id)},
    ).all()
    for status, total in rows:
        key = str(status)
        counts[key] = counts.get(key, 0) + int(total)
    return counts


def list_jobs(
    db: Session,
    *,
    job_type: str | None = None,
    status: str | None = None,
    source: str | None = None,
    symbol: str | None = None,
    schedule_id: int | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """Lịch sử tác vụ — lọc + phân trang server-side (không nạp toàn bộ vào RAM)."""
    page, page_size = clamp_page(page, page_size)
    where = ["1 = 1"]
    params: dict[str, Any] = {}

    if job_type and job_type != "all":
        if job_type not in catalog.JOB_TYPES:
            raise AdminActionError(422, "Loại dữ liệu lọc không hợp lệ.")
        where.append("j.job_type = :job_type")
        params["job_type"] = job_type
    if status and status != "all":
        normalized_status = str(status).upper()
        if normalized_status not in catalog.JOB_STATUSES:
            raise AdminActionError(422, "Trạng thái lọc không hợp lệ.")
        where.append("j.status = :status")
        params["status"] = normalized_status
    if source and source != "all":
        where.append("j.source_code = :source")
        params["source"] = str(source)
    if symbol:
        cleaned = catalog.normalize_symbol(symbol)
        if cleaned is None:
            raise AdminActionError(422, "Mã chứng khoán không hợp lệ.")
        where.append(
            "EXISTS (SELECT 1 FROM sync_job_items i WHERE i.job_id = j.id "
            "AND UPPER(i.symbol) = :symbol)"
        )
        params["symbol"] = cleaned
    if schedule_id is not None:
        where.append("j.schedule_id = :schedule_id")
        params["schedule_id"] = int(schedule_id)
    if date_from is not None:
        where.append("j.created_at >= :date_from")
        params["date_from"] = date_from
    if date_to is not None:
        where.append("j.created_at <= :date_to")
        params["date_to"] = date_to
    if search and str(search).strip():
        text_search = str(search).strip()[:100]
        where.append(
            "(j.created_by_username LIKE :like ESCAPE '!' "
            "OR j.scope_value LIKE :like ESCAPE '!' "
            "OR j.error_message LIKE :like ESCAPE '!' "
            "OR CAST(j.id AS CHAR) = :exact)"
        )
        params["like"] = _like_pattern(text_search)
        params["exact"] = text_search

    where_sql = " AND ".join(where)
    total = int(
        db.execute(
            text(f"SELECT COUNT(*) FROM sync_jobs j WHERE {where_sql}"), params
        ).scalar()
        or 0
    )
    columns = ", ".join("j." + column.strip() for column in _job_columns(db).split(","))
    rows = db.execute(
        text(
            f"SELECT {columns} FROM sync_jobs j WHERE {where_sql} "
            "ORDER BY j.id DESC LIMIT :limit OFFSET :offset"
        ),
        {**params, "limit": page_size, "offset": (page - 1) * page_size},
    ).mappings().all()
    return {
        "items": [serialize_job(dict(row)) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages(total, page_size),
        "generated_at": _iso(utcnow()),
    }

def get_job_detail(db: Session, job_id: int) -> dict[str, Any]:
    job = _require_job(db, job_id)
    payload = serialize_job(job)
    payload["item_counts"] = _item_counts(db, int(job_id))
    logs_count = 0
    if table_exists(db, "sync_job_logs"):
        logs_count = int(
            db.execute(
                text("SELECT COUNT(*) FROM sync_job_logs WHERE job_id = :job_id"),
                {"job_id": int(job_id)},
            ).scalar()
            or 0
        )
    payload["logs_count"] = logs_count
    failed = db.execute(
        text(
            "SELECT symbol, item_key, message, error_detail, attempts, source_code "
            "FROM sync_job_items WHERE job_id = :job_id AND status = 'FAILED' "
            "ORDER BY id LIMIT 10"
        ),
        {"job_id": int(job_id)},
    ).mappings().all()
    payload["failed_items_sample"] = [
        {
            "symbol": row.get("symbol") or row.get("item_key"),
            "message": row.get("message"),
            "error_detail": row.get("error_detail"),
            "attempts": to_int(row.get("attempts")),
            "source_code": row.get("source_code"),
        }
        for row in failed
    ]
    return payload


def list_job_items(
    db: Session,
    job_id: int,
    *,
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    _require_job(db, job_id)
    page, page_size = clamp_page(page, page_size)
    where = ["job_id = :job_id"]
    params: dict[str, Any] = {"job_id": int(job_id)}
    if status and status != "all":
        normalized_status = str(status).upper()
        if normalized_status not in catalog.ITEM_STATUSES:
            raise AdminActionError(422, "Trạng thái đơn vị lọc không hợp lệ.")
        where.append("status = :status")
        params["status"] = normalized_status
    where_sql = " AND ".join(where)
    total = int(
        db.execute(
            text(f"SELECT COUNT(*) FROM sync_job_items WHERE {where_sql}"), params
        ).scalar()
        or 0
    )
    rows = db.execute(
        text(
            "SELECT id, job_id, item_key, symbol, status, attempts, records_updated, "
            "source_code, message, error_detail, started_at, finished_at "
            f"FROM sync_job_items WHERE {where_sql} ORDER BY id LIMIT :limit OFFSET :offset"
        ),
        {**params, "limit": page_size, "offset": (page - 1) * page_size},
    ).mappings().all()
    items = [
        {
            "id": int(row["id"]),
            "job_id": int(row["job_id"]),
            "item_key": row["item_key"],
            "symbol": row.get("symbol"),
            "status": row["status"],
            "attempts": to_int(row.get("attempts")),
            "records_updated": to_int(row.get("records_updated")),
            "source_code": row.get("source_code"),
            "message": row.get("message"),
            "error_detail": row.get("error_detail"),
            "started_at": _iso(row.get("started_at")),
            "finished_at": _iso(row.get("finished_at")),
        }
        for row in rows
    ]
    return {
        "job_id": int(job_id),
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages(total, page_size),
        "counts": _item_counts(db, int(job_id)),
    }


def list_job_logs(db: Session, job_id: int, *, limit: int = 200) -> dict[str, Any]:
    _require_job(db, job_id)
    if not table_exists(db, "sync_job_logs"):
        return {"job_id": int(job_id), "logs": []}
    safe_limit = max(1, min(1000, int(limit or 200)))
    rows = db.execute(
        text(
            "SELECT id, level, message, detail, created_at FROM sync_job_logs "
            "WHERE job_id = :job_id ORDER BY id DESC LIMIT :limit"
        ),
        {"job_id": int(job_id), "limit": safe_limit},
    ).mappings().all()
    return {
        "job_id": int(job_id),
        "logs": [
            {
                "id": int(row["id"]),
                "level": row["level"],
                "message": row["message"],
                "detail": row.get("detail"),
                "created_at": _iso(row.get("created_at")),
            }
            for row in reversed(list(rows))
        ],
    }

def cancel_job(
    db: Session,
    *,
    admin: User,
    job_id: int,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Hủy job đang chờ hoặc yêu cầu dừng an toàn job đang chạy."""
    job = _require_job(db, job_id)
    status = str(job["status"])
    now = utcnow()
    if status == catalog.STATUS_PENDING:
        with audited_transaction(db):
            db.execute(
                text(
                    "UPDATE sync_jobs SET status = 'CANCELLED', cancel_requested = 1, "
                    "active_dedupe_key = NULL, error_message = :msg, finished_at = :now, "
                    "updated_at = :now WHERE id = :id AND status = 'PENDING'"
                ),
                {
                    "msg": "Đã hủy bởi quản trị viên",
                    "now": now,
                    "id": int(job_id),
                },
            )
            db.execute(
                text(
                    "UPDATE sync_job_items SET status = 'CANCELLED', "
                    "message = 'Đã hủy theo tác vụ', updated_at = :now "
                    "WHERE job_id = :id AND status = 'PENDING'"
                ),
                {"now": now, "id": int(job_id)},
            )
            record_admin_audit(
                db,
                admin=admin,
                action=ACTION_SYNC_JOB_CANCEL,
                target_username=f"sync_job:{job_id}",
                metadata={"job_id": int(job_id), "mode": "pending_cancelled"},
                ip_address=ip_address,
                commit=False,
            )
            db.commit()
        return {
            "ok": True,
            "job_id": int(job_id),
            "status": catalog.STATUS_CANCELLED,
            "cancel_requested": False,
            "job": get_job_detail(db, job_id),
        }

    if status in (catalog.STATUS_RUNNING, catalog.STATUS_CANCEL_REQUESTED):
        with audited_transaction(db):
            db.execute(
                text(
                    "UPDATE sync_jobs SET status = 'CANCEL_REQUESTED', "
                    "cancel_requested = 1, updated_at = :now "
                    "WHERE id = :id AND status IN ('RUNNING', 'CANCEL_REQUESTED')"
                ),
                {"now": now, "id": int(job_id)},
            )
            record_admin_audit(
                db,
                admin=admin,
                action=ACTION_SYNC_JOB_CANCEL,
                target_username=f"sync_job:{job_id}",
                metadata={"job_id": int(job_id), "mode": "cancel_requested"},
                ip_address=ip_address,
                commit=False,
            )
            db.commit()
        return {
            "ok": True,
            "job_id": int(job_id),
            "status": catalog.STATUS_CANCEL_REQUESTED,
            "cancel_requested": True,
            "job": get_job_detail(db, job_id),
        }

    raise AdminActionError(409, "Tác vụ đã kết thúc — không thể hủy.")


def retry_job(
    db: Session,
    *,
    admin: User,
    job_id: int,
    only_failed: bool = False,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Retry toàn bộ job hoặc chỉ các mã thất bại (tạo job mới, giữ lịch sử)."""
    job = _require_job(db, job_id)
    status = str(job["status"])
    if status in catalog.ACTIVE_STATUSES:
        raise AdminActionError(409, "Tác vụ đang chờ/đang chạy — không cần retry.")

    meta = catalog.job_meta(str(job["job_type"]))
    if not meta or not meta.get("supported"):
        raise AdminActionError(422, "Loại dữ liệu này không còn được hỗ trợ để retry.")
    granularity = meta.get("granularity")
    is_dataset_like = granularity in (
        catalog.GRANULARITY_DATASET,
        catalog.GRANULARITY_JOB,
    )
    override: list[str] | None = None

    if only_failed:
        rows = db.execute(
            text(
                "SELECT symbol, item_key FROM sync_job_items "
                "WHERE job_id = :id AND status = 'FAILED' ORDER BY id"
            ),
            {"id": int(job_id)},
        ).all()
        if is_dataset_like:
            if not rows:
                raise AdminActionError(422, "Tác vụ này không có đơn vị thất bại để retry.")
        else:
            symbols = [str(row[0]) for row in rows if row and row[0]]
            if not symbols:
                raise AdminActionError(422, "Không có mã thất bại để retry.")
            override = symbols
        audit_action = ACTION_SYNC_JOB_RETRY_FAILED
    else:
        if not is_dataset_like:
            # ADMIN05C: không chạy lại các mã đã SUCCESS (tránh ghi trùng dữ liệu);
            # chỉ tạo lại cho mã lỗi/bị hủy/chưa xong. Nếu tất cả đã SUCCESS ⇒
            # giữ hành vi cũ (chạy lại toàn bộ danh sách của job).
            rows = db.execute(
                text(
                    "SELECT symbol FROM sync_job_items WHERE job_id = :id "
                    "AND symbol IS NOT NULL AND status <> 'SUCCESS' ORDER BY id"
                ),
                {"id": int(job_id)},
            ).all()
            symbols = [str(row[0]) for row in rows if row and row[0]]
            if not symbols:
                rows = db.execute(
                    text(
                        "SELECT symbol FROM sync_job_items WHERE job_id = :id "
                        "AND symbol IS NOT NULL ORDER BY id"
                    ),
                    {"id": int(job_id)},
                ).all()
                symbols = [str(row[0]) for row in rows if row and row[0]]
            if symbols:
                override = symbols
        audit_action = ACTION_SYNC_JOB_RETRY

    scope_type = str(job["scope_type"])
    scope_value = str(job.get("scope_value") or "")
    scope_symbols = override if scope_type in ("symbol", "symbols") and override else None
    if scope_type in ("symbol", "symbols") and not scope_symbols:
        scope_symbols = [s for s in scope_value.split(",") if s]
    new_job = create_job(
        db,
        job_type=str(job["job_type"]),
        source_code=str(job["source_code"]),
        scope_type=scope_type,
        symbols=scope_symbols,
        exchange=scope_value if scope_type == "exchange" else None,
        options=parse_json_dict(job.get("params")),
        admin=admin,
        schedule_id=job.get("schedule_id"),
        parent_job_id=int(job_id),
        item_symbols_override=override,
        confirm_all=True,
        audit_action=audit_action,
        ip_address=ip_address,
        check_cron=True,
    )
    return {"ok": True, "previous_job_id": int(job_id), "job": new_job}

@contextmanager
def _claim_lock(db: Session) -> Iterator[bool]:
    """Khoá liên tiến trình cho thao tác claim (GET_LOCK trên MariaDB)."""
    from app.services.data_sync_common import is_mysql, semantic_lock_name

    if is_mysql(db):
        name = semantic_lock_name()
        try:
            got = db.execute(
                text("SELECT GET_LOCK(:name, :timeout)"), {"name": name, "timeout": 5}
            ).scalar()
        except SQLAlchemyError:
            got = 0
        if not got or int(got) != 1:
            yield False
            return
        try:
            yield True
        finally:
            try:
                db.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": name})
            except SQLAlchemyError:
                pass
        return
    acquired = _CLAIM_THREAD_LOCK.acquire(timeout=5)
    try:
        yield acquired
    finally:
        if acquired:
            _CLAIM_THREAD_LOCK.release()


def claim_job(
    db: Session,
    *,
    worker_id: str,
    lease_seconds: int | None = None,
    max_concurrent: int | None = None,
    capabilities: list[str] | tuple[str, ...] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Nhận 1 job PENDING theo priority — nguyên tử, 2 worker không trùng job.

    ADMIN05C: giới hạn ``max_concurrent`` tính **theo từng worker** (mỗi VPS 1
    job nặng) và lọc theo ``capabilities`` (worker chỉ nhận loại dữ liệu nó hỗ trợ).
    """
    import secrets

    settings = get_settings()
    lease = int(lease_seconds or settings.SYNC_WORKER_LEASE_SECONDS)
    limit = max(1, int(max_concurrent or settings.SYNC_MAX_CONCURRENT_JOBS))
    allowed = [str(item).strip() for item in (capabilities or []) if str(item).strip()]
    current_time = now or utcnow()
    with _claim_lock(db) as locked:
        if not locked:
            return None
        running = int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM sync_jobs WHERE worker_id = :worker "
                    "AND status IN ('RUNNING', 'CANCEL_REQUESTED')"
                ),
                {"worker": worker_id},
            ).scalar()
            or 0
        )
        if running >= limit:
            return None
        candidate_sql = (
            "SELECT id FROM sync_jobs WHERE status = 'PENDING' {type_filter} "
            "ORDER BY priority ASC, id ASC LIMIT 1"
        )
        params: dict[str, Any] = {}
        if allowed:
            marks = []
            for index, value in enumerate(allowed):
                key = f"cap{index}"
                marks.append(f":{key}")
                params[key] = value
            type_filter = f"AND job_type IN ({', '.join(marks)})"
        else:
            type_filter = ""
        candidate = db.execute(
            text(candidate_sql.format(type_filter=type_filter)), params
        ).first()
        if candidate is None:
            return None
        job_id = int(candidate[0])
        token = secrets.token_hex(16)
        result = db.execute(
            text(
                "UPDATE sync_jobs SET status = 'RUNNING', worker_id = :worker, "
                "lease_token = :token, lease_expires_at = :expires, heartbeat_at = :now, "
                "started_at = COALESCE(started_at, :now), updated_at = :now "
                "WHERE id = :id AND status = 'PENDING'"
            ),
            {
                "worker": worker_id,
                "token": token,
                "expires": current_time + timedelta(seconds=lease),
                "now": current_time,
                "id": job_id,
            },
        )
        if int(result.rowcount or 0) != 1:
            db.rollback()
            return None
        db.commit()

    _touch_worker(db, worker_id, status="BUSY", current_job_id=job_id, now=current_time)
    return {"job_id": job_id, "lease_token": token, "lease_seconds": lease}


def heartbeat_job(
    db: Session,
    *,
    job_id: int,
    worker_id: str,
    lease_token: str,
    lease_seconds: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Gia hạn lease + đọc cờ hủy. ``None`` ⇒ worker đã mất quyền với job."""
    settings = get_settings()
    lease = int(lease_seconds or settings.SYNC_WORKER_LEASE_SECONDS)
    current_time = now or utcnow()
    row = db.execute(
        text(
            "SELECT status, cancel_requested FROM sync_jobs "
            "WHERE id = :id AND worker_id = :worker AND lease_token = :token"
        ),
        {"id": int(job_id), "worker": worker_id, "token": lease_token},
    ).mappings().first()
    if row is None:
        return None
    status = str(row["status"])
    if status not in (catalog.STATUS_RUNNING, catalog.STATUS_CANCEL_REQUESTED):
        return {"status": status, "cancel_requested": True}
    db.execute(
        text(
            "UPDATE sync_jobs SET heartbeat_at = :now, lease_expires_at = :expires, "
            "updated_at = :now WHERE id = :id AND lease_token = :token"
        ),
        {
            "now": current_time,
            "expires": current_time + timedelta(seconds=lease),
            "id": int(job_id),
            "token": lease_token,
        },
    )
    db.commit()
    return {
        "status": status,
        "cancel_requested": bool(to_int(row.get("cancel_requested"))),
        "lease_seconds": lease,
        "lease_expires_at": _iso(current_time + timedelta(seconds=lease)),
    }


def set_job_progress(
    db: Session,
    *,
    job_id: int,
    worker_id: str,
    lease_token: str,
    message: str | None = None,
    checkpoint: dict[str, Any] | None = None,
    item_id: int | None = None,
    item_status: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Cập nhật bước đang chạy + checkpoint bền (chỉ khi còn giữ lease).

    Trả ``False`` nếu worker đã mất lease (bị worker khác nhận) ⇒ caller dừng ngay.
    """
    current_time = now or utcnow()
    columns = table_columns(db, "sync_jobs")
    sets = ["heartbeat_at = :now", "updated_at = :now"]
    params: dict[str, Any] = {
        "now": current_time,
        "id": int(job_id),
        "worker": worker_id,
        "token": lease_token,
    }
    if message is not None and "progress_message" in columns:
        sets.append("progress_message = :message")
        params["message"] = str(message)[:255] or None
    if checkpoint is not None and "checkpoint" in columns:
        sets.append("checkpoint = :checkpoint")
        params["checkpoint"] = dump_json(checkpoint)
    result = db.execute(
        text(
            f"UPDATE sync_jobs SET {', '.join(sets)} WHERE id = :id "
            "AND worker_id = :worker AND lease_token = :token "
            "AND status IN ('RUNNING', 'CANCEL_REQUESTED')"
        ),
        params,
    )
    db.commit()
    if int(result.rowcount or 0) != 1:
        return False
    if item_id is not None and item_status:
        db.execute(
            text(
                "UPDATE sync_job_items SET status = COALESCE(:status, status), "
                "last_heartbeat_at = :now, updated_at = :now "
                "WHERE id = :item_id AND job_id = :job_id AND status = 'PENDING'"
            ),
            {
                "status": item_status,
                "now": current_time,
                "item_id": int(item_id),
                "job_id": int(job_id),
            },
        )
        db.commit()
    return True


def read_job_checkpoint(db: Session, job_id: int) -> dict[str, Any]:
    """Đọc checkpoint bền của job (rỗng nếu chưa có/cột chưa migrate)."""
    if "checkpoint" not in table_columns(db, "sync_jobs"):
        return {}
    value = db.execute(
        text("SELECT checkpoint FROM sync_jobs WHERE id = :id"), {"id": int(job_id)}
    ).scalar()
    return parse_json_dict(value)

def _touch_worker(
    db: Session,
    worker_id: str,
    *,
    status: str | None = None,
    current_job_id: int | None | str = "keep",
    now: datetime | None = None,
) -> None:
    """Cập nhật nhanh trạng thái worker (nếu bảng ``sync_workers`` tồn tại)."""
    if not table_exists(db, "sync_workers"):
        return
    try:
        sets = ["last_heartbeat_at = :now", "updated_at = :now"]
        params: dict[str, Any] = {"now": now or utcnow(), "worker_id": worker_id}
        if status is not None:
            sets.append("status = :status")
            params["status"] = status
        if current_job_id != "keep":
            sets.append("current_job_id = :job_id")
            params["job_id"] = current_job_id
        db.execute(
            text(f"UPDATE sync_workers SET {', '.join(sets)} WHERE worker_id = :worker_id"),
            params,
        )
        db.commit()
    except SQLAlchemyError:
        db.rollback()


def _sanitize_log_text(value: Any, limit: int) -> str:
    """Loại thông tin nhạy cảm + cắt độ dài trước khi ghi ``sync_job_logs``."""
    import re as _re

    text_value = str(value or "")
    # Redact Bearer trước, rồi mới che các cặp key=value nhạy cảm.
    text_value = _re.sub(r"(?i)bearer\s+[A-Za-z0-9._\-]+", "Bearer ***", text_value)
    text_value = _re.sub(
        r"(?i)(password|passwd|secret|token|api[_-]?key|authorization)"
        r"(\s*[=:]\s*)\S+",
        r"\1\2***",
        text_value,
    )
    text_value = text_value.replace("\r", " ").replace("\n", " ")
    return text_value[:limit]


def log_job(
    db: Session,
    job_id: int,
    level: str,
    message: str,
    detail: str | None = None,
) -> None:
    """Ghi 1 dòng log cho job (giới hạn số dòng/job, không chứa secret)."""
    if not table_exists(db, "sync_job_logs"):
        return
    settings = get_settings()
    max_rows = int(settings.SYNC_LOG_MAX_ROWS_PER_JOB)
    try:
        count = int(
            db.execute(
                text("SELECT COUNT(*) FROM sync_job_logs WHERE job_id = :id"),
                {"id": int(job_id)},
            ).scalar()
            or 0
        )
        if count >= max_rows:
            keep_from = db.execute(
                text(
                    "SELECT id FROM sync_job_logs WHERE job_id = :id "
                    "ORDER BY id DESC LIMIT 1 OFFSET :offset"
                ),
                {"id": int(job_id), "offset": max_rows - 1},
            ).scalar()
            if keep_from is not None:
                db.execute(
                    text("DELETE FROM sync_job_logs WHERE job_id = :id AND id < :cut"),
                    {"id": int(job_id), "cut": int(keep_from)},
                )
        db.execute(
            text(
                "INSERT INTO sync_job_logs (job_id, level, message, detail, created_at) "
                "VALUES (:job_id, :level, :message, :detail, :now)"
            ),
            {
                "job_id": int(job_id),
                "level": str(level or "INFO").upper()[:10],
                "message": _sanitize_log_text(message, 500) or "(trống)",
                "detail": _sanitize_log_text(detail, 1000) if detail else None,
                "now": utcnow(),
            },
        )
        db.commit()
    except SQLAlchemyError as exc:  # noqa: BLE001 — log lỗi không làm hỏng job
        db.rollback()
        logger.warning("Không ghi được log job %s: %s", job_id, type(exc).__name__)

def lease_is_valid(db: Session, job_id: int, lease_token: str) -> bool:
    """Worker còn giữ lease của job hay không (fencing token — ADMIN05C)."""
    row = db.execute(
        text(
            "SELECT 1 FROM sync_jobs WHERE id = :id AND lease_token = :token "
            "AND status IN ('RUNNING', 'CANCEL_REQUESTED')"
        ),
        {"id": int(job_id), "token": str(lease_token or "")},
    ).first()
    return row is not None


def record_item_result(
    db: Session,
    *,
    job_id: int,
    item_id: int,
    status: str,
    records_updated: int = 0,
    source_code: str | None = None,
    message: str | None = None,
    error_detail: str | None = None,
    attempts: int | None = None,
    now: datetime | None = None,
    lease_token: str | None = None,
) -> bool:
    """Ghi kết quả 1 đơn vị + cộng dồn tiến độ job (transaction ngắn).

    ``lease_token`` (fencing): nếu worker cũ gửi kết quả sau khi job đã được
    worker mới nhận ⇒ trả ``False`` và **không ghi gì** (chống ghi đè dữ liệu
    bằng kết quả của lease cũ).
    """
    if status not in catalog.ITEM_STATUSES:
        raise ValueError(f"Trạng thái đơn vị không hợp lệ: {status}")
    if lease_token is not None and not lease_is_valid(db, job_id, lease_token):
        return False
    current_time = now or utcnow()
    db.execute(
        text(
            "UPDATE sync_job_items SET status = :status, attempts = COALESCE(:attempts, attempts), "
            "records_updated = :records, source_code = COALESCE(:source, source_code), "
            "message = :message, error_detail = :error, finished_at = :now, updated_at = :now "
            "WHERE id = :item_id AND job_id = :job_id"
        ),
        {
            "status": status,
            "attempts": attempts,
            "records": max(0, int(records_updated or 0)),
            "source": source_code,
            "message": (message or None) and str(message)[:255],
            "error": (error_detail or None) and str(error_detail)[:1000],
            "now": current_time,
            "item_id": int(item_id),
            "job_id": int(job_id),
        },
    )
    counts = db.execute(
        text(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status = 'PENDING' THEN 0 ELSE 1 END) AS processed, "
            "SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS success, "
            "SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed, "
            "SUM(CASE WHEN status = 'SKIPPED' THEN 1 ELSE 0 END) AS skipped, "
            "COALESCE(SUM(records_updated), 0) AS records "
            "FROM sync_job_items WHERE job_id = :job_id"
        ),
        {"job_id": int(job_id)},
    ).mappings().first()
    total = to_int(counts.get("total") if counts else 0)
    processed = to_int(counts.get("processed") if counts else 0)
    percent = round(processed * 100.0 / total, 2) if total > 0 else 0.0
    db.execute(
        text(
            "UPDATE sync_jobs SET total_items = :total, processed_items = :processed, "
            "success_items = :success, failed_items = :failed, skipped_items = :skipped, "
            "records_updated = :records, progress_percent = :percent, "
            "heartbeat_at = :now, updated_at = :now WHERE id = :job_id"
        ),
        {
            "total": total,
            "processed": processed,
            "success": to_int(counts.get("success") if counts else 0),
            "failed": to_int(counts.get("failed") if counts else 0),
            "skipped": to_int(counts.get("skipped") if counts else 0),
            "records": to_int(counts.get("records") if counts else 0),
            "percent": percent,
            "now": current_time,
            "job_id": int(job_id),
        },
    )
    db.commit()
    return True


def finish_job(
    db: Session,
    *,
    job_id: int,
    status: str,
    error_message: str | None = None,
    now: datetime | None = None,
    lease_token: str | None = None,
) -> dict[str, Any] | None:
    """Kết thúc job: chốt số liệu theo item thực tế, nhả lease + khoá chống trùng.

    ``lease_token`` (fencing): nếu job đã bị worker khác nhận (lease cũ) ⇒ trả
    ``None`` và **không** chốt job (worker mới tiếp tục sở hữu).
    """
    if status not in catalog.TERMINAL_STATUSES:
        raise ValueError(f"Trạng thái kết thúc không hợp lệ: {status}")
    current_time = now or utcnow()
    if lease_token is not None and not lease_is_valid(db, job_id, lease_token):
        return None
    counts = db.execute(
        text(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status IN ('SUCCESS', 'FAILED', 'SKIPPED', 'CANCELLED') THEN 1 ELSE 0 END) AS processed, "
            "SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS success, "
            "SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed, "
            "SUM(CASE WHEN status = 'SKIPPED' THEN 1 ELSE 0 END) AS skipped, "
            "COALESCE(SUM(records_updated), 0) AS records "
            "FROM sync_job_items WHERE job_id = :job_id"
        ),
        {"job_id": int(job_id)},
    ).mappings().first()
    total = to_int(counts.get("total") if counts else 0)
    processed = to_int(counts.get("processed") if counts else 0)
    percent = round(processed * 100.0 / total, 2) if total > 0 else 100.0
    db.execute(
        text(
            "UPDATE sync_jobs SET status = :status, total_items = :total, "
            "processed_items = :processed, success_items = :success, "
            "failed_items = :failed, skipped_items = :skipped, "
            "records_updated = :records, progress_percent = :percent, "
            "error_message = :error, finished_at = :now, updated_at = :now, "
            "lease_token = NULL, lease_expires_at = NULL, active_dedupe_key = NULL "
            "WHERE id = :job_id"
        ),
        {
            "status": status,
            "total": total,
            "processed": processed,
            "success": to_int(counts.get("success") if counts else 0),
            "failed": to_int(counts.get("failed") if counts else 0),
            "skipped": to_int(counts.get("skipped") if counts else 0),
            "records": to_int(counts.get("records") if counts else 0),
            "percent": percent,
            "error": (error_message or None) and str(error_message)[:500],
            "now": current_time,
            "job_id": int(job_id),
        },
    )
    db.commit()
    return get_job_detail(db, job_id)

def recover_stale_jobs(
    db: Session,
    *,
    now: datetime | None = None,
    lease_grace_seconds: int = 0,
    heartbeat_timeout: int | None = None,
) -> list[dict[str, Any]]:
    """Phát hiện worker mất heartbeat ⇒ phục hồi có giới hạn hoặc INTERRUPTED.

    - Job ``CANCEL_REQUESTED`` của worker chết ⇒ ``CANCELLED``.
    - Job ``RUNNING``: nếu còn lượt phục hồi (``retry_count < max_retries``) ⇒
      đưa lại ``PENDING`` (giữ các mã đã xong); quá lượt ⇒ ``INTERRUPTED``.
    - Không tự động chạy lại vô hạn; worker chết được đánh dấu ``OFFLINE``.
    """
    settings = get_settings()
    current_time = now or utcnow()
    timeout_seconds = int(heartbeat_timeout or settings.SYNC_WORKER_HEARTBEAT_TIMEOUT_SECONDS)
    rows = db.execute(
        text(
            "SELECT id, status, worker_id, retry_count, max_retries, heartbeat_at, "
            "lease_expires_at FROM sync_jobs "
            "WHERE status IN ('RUNNING', 'CANCEL_REQUESTED')"
        )
    ).mappings().all()
    actions: list[dict[str, Any]] = []
    for row in rows:
        heartbeat = parse_dt(row.get("heartbeat_at"))
        lease = parse_dt(row.get("lease_expires_at"))
        stale = False
        if lease is not None and lease < current_time:
            stale = True
        elif heartbeat is not None and heartbeat + timedelta(seconds=timeout_seconds) < current_time:
            stale = True
        if not stale:
            continue
        job_id = int(row["id"])
        worker_id = row.get("worker_id")
        status = str(row["status"])
        if worker_id:
            db.execute(
                text(
                    "UPDATE sync_workers SET status = 'OFFLINE', current_job_id = NULL, "
                    "last_error = :err, updated_at = :now WHERE worker_id = :worker_id "
                    "AND (current_job_id = :job_id OR current_job_id IS NULL)"
                ),
                {
                    "err": f"Mất heartbeat khi đang chạy job #{job_id}",
                    "now": current_time,
                    "worker_id": worker_id,
                    "job_id": job_id,
                },
            )
        if status == catalog.STATUS_CANCEL_REQUESTED:
            db.execute(
                text(
                    "UPDATE sync_job_items SET status = 'CANCELLED', "
                    "message = 'Worker dừng khi đang hủy tác vụ', updated_at = :now "
                    "WHERE job_id = :id AND status = 'PENDING'"
                ),
                {"now": current_time, "id": job_id},
            )
            db.commit()
            finish_job(
                db,
                job_id=job_id,
                status=catalog.STATUS_CANCELLED,
                error_message="Đã hủy (worker dừng trước khi hoàn tất yêu cầu hủy).",
                now=current_time,
            )
            log_job(db, job_id, "WARNING", "Worker mất heartbeat khi đang hủy — chốt CANCELLED.")
            actions.append({"job_id": job_id, "action": "cancelled"})
            continue

        retry_count = to_int(row.get("retry_count"))
        max_retries = to_int(row.get("max_retries"), int(settings.SYNC_JOB_RECOVERY_MAX_RETRIES))
        if retry_count < max_retries:
            db.execute(
                text(
                    "UPDATE sync_jobs SET status = 'PENDING', retry_count = :retry_count, "
                    "worker_id = NULL, lease_token = NULL, lease_expires_at = NULL, "
                    "heartbeat_at = NULL, error_message = :msg, updated_at = :now "
                    "WHERE id = :id AND status = 'RUNNING'"
                ),
                {
                    "retry_count": retry_count + 1,
                    "msg": "Phục hồi sau khi worker mất heartbeat",
                    "now": current_time,
                    "id": job_id,
                },
            )
            db.commit()
            log_job(
                db,
                job_id,
                "WARNING",
                f"Worker {worker_id or '?'} mất heartbeat — đưa lại hàng đợi "
                f"(lần phục hồi {retry_count + 1}/{max_retries}).",
            )
            actions.append({"job_id": job_id, "action": "requeued"})
            continue

        db.execute(
            text(
                "UPDATE sync_job_items SET status = 'CANCELLED', "
                "message = 'Gián đoạn do worker dừng bất thường', updated_at = :now "
                "WHERE job_id = :id AND status = 'PENDING'"
            ),
            {"now": current_time, "id": job_id},
        )
        db.commit()
        finish_job(
            db,
            job_id=job_id,
            status=catalog.STATUS_INTERRUPTED,
            error_message="Worker mất heartbeat — tác vụ bị gián đoạn (đã hết lượt phục hồi).",
            now=current_time,
        )
        log_job(db, job_id, "ERROR", "Worker mất heartbeat quá số lần cho phép — INTERRUPTED.")
        actions.append({"job_id": job_id, "action": "interrupted"})
    return actions

def prune_history(db: Session, *, now: datetime | None = None) -> dict[str, int]:
    """Dọn lịch sử job/log quá hạn retention (không chạm dữ liệu nghiệp vụ)."""
    settings = get_settings()
    current_time = now or utcnow()
    history_cutoff = current_time - timedelta(days=int(settings.SYNC_HISTORY_RETENTION_DAYS))
    log_cutoff = current_time - timedelta(days=int(settings.SYNC_LOG_RETENTION_DAYS))
    deleted_jobs = 0
    deleted_logs = 0
    try:
        job_rows = db.execute(
            text(
                "SELECT id FROM sync_jobs WHERE status IN "
                "('SUCCESS', 'PARTIAL_SUCCESS', 'FAILED', 'CANCELLED', 'INTERRUPTED') "
                "AND finished_at IS NOT NULL AND finished_at < :cutoff "
                "ORDER BY id LIMIT 200"
            ),
            {"cutoff": history_cutoff},
        ).all()
        job_ids = [int(r[0]) for r in job_rows]
        for offset in range(0, len(job_ids), 100):
            chunk = job_ids[offset : offset + 100]
            if not chunk:
                continue
            params: dict[str, Any] = {}
            marks: list[str] = []
            for index, value in enumerate(chunk):
                key = f"j{index}"
                marks.append(f":{key}")
                params[key] = value
            in_sql = ", ".join(marks)
            if table_exists(db, "sync_job_items"):
                db.execute(text(f"DELETE FROM sync_job_items WHERE job_id IN ({in_sql})"), params)
            if table_exists(db, "sync_job_logs"):
                db.execute(text(f"DELETE FROM sync_job_logs WHERE job_id IN ({in_sql})"), params)
            db.execute(text(f"DELETE FROM sync_jobs WHERE id IN ({in_sql})"), params)
            deleted_jobs += len(chunk)
        if table_exists(db, "sync_job_logs"):
            before = int(db.execute(text("SELECT COUNT(*) FROM sync_job_logs")).scalar() or 0)
            db.execute(
                text(
                    "DELETE FROM sync_job_logs WHERE created_at < :cutoff "
                    "AND job_id IN (SELECT id FROM sync_jobs WHERE status IN "
                    "('SUCCESS', 'PARTIAL_SUCCESS', 'FAILED', 'CANCELLED', 'INTERRUPTED'))"
                ),
                {"cutoff": log_cutoff},
            )
            after = int(db.execute(text("SELECT COUNT(*) FROM sync_job_logs")).scalar() or 0)
            deleted_logs = max(0, before - after)
        db.commit()
    except SQLAlchemyError as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("Không dọn được lịch sử sync: %s", type(exc).__name__)
    return {"deleted_jobs": deleted_jobs, "deleted_logs": deleted_logs}

def get_job_types_catalog(db: Session) -> dict[str, Any]:
    """17 loại dữ liệu + trạng thái hỗ trợ thật + nguồn khả dụng cho UI."""
    data_sources.ensure_seeded(db)
    enabled_sources: list[dict[str, Any]] = []
    if table_exists(db, "data_sources"):
        enabled_sources = [
            {"code": str(r[0]), "name": str(r[1])}
            for r in db.execute(
                text(
                    "SELECT code, name FROM data_sources WHERE enabled = 1 "
                    "AND status = 'ACTIVE' ORDER BY priority ASC, code ASC"
                )
            ).all()
        ]
    items = []
    for code, meta in catalog.JOB_TYPES.items():
        supported = bool(meta.get("supported"))
        sources = [
            source
            for source in (meta.get("sources") or ())
            if catalog.provider_supports(source, code)
        ]
        items.append(
            {
                "code": code,
                "label": meta["label"],
                "supported": supported,
                "granularity": meta.get("granularity"),
                "scopes": list(meta.get("scopes") or ()),
                "sources": sources,
                "description": meta.get("description"),
                "reason": meta.get("reason"),
                "supports_pages": code == "news",
                "requires_confirmation_all": True,
            }
        )
    system_items = [
        {
            "code": code,
            "label": meta["label"],
            "supported": True,
            "granularity": meta.get("granularity"),
            "scopes": list(meta.get("scopes") or ()),
            "sources": [],
            "description": meta.get("description"),
            "internal": True,
            "requires_confirmation_all": False,
        }
        for code, meta in catalog.SYSTEM_JOB_TYPES.items()
    ]
    return {
        "job_types": items,
        "supported_count": sum(1 for item in items if item["supported"]),
        "unsupported_count": sum(1 for item in items if not item["supported"]),
        "system_job_types": system_items,
        "enabled_sources": enabled_sources,
        "exchanges": list(catalog.EXCHANGES),
        "generated_at": _iso(utcnow()),
    }

def get_dashboard(db: Session, *, now: datetime | None = None) -> dict[str, Any]:
    """Số liệu tổng quan đồng bộ — 100% dữ liệu thật từ DB."""
    if not table_exists(db, "sync_jobs"):
        raise AdminActionError(
            503,
            "Bảng đồng bộ chưa được khởi tạo. Hãy chạy migration 0007_data_sync_management.",
        )
    settings = get_settings()
    current_time = now or utcnow()
    status_counts = {status: 0 for status in catalog.JOB_STATUSES}
    for status, total in db.execute(
        text("SELECT status, COUNT(*) FROM sync_jobs GROUP BY status")
    ).all():
        key = str(status)
        status_counts[key] = status_counts.get(key, 0) + int(total)
    total_jobs = sum(status_counts.values())

    last_row = db.execute(
        text(f"SELECT {_job_columns(db)} FROM sync_jobs ORDER BY id DESC LIMIT 1")
    ).mappings().first()
    last_success_row = db.execute(
        text(
            f"SELECT {_job_columns(db)} FROM sync_jobs WHERE status = 'SUCCESS' "
            "ORDER BY finished_at DESC, id DESC LIMIT 1"
        )
    ).mappings().first()

    durations: list[float] = []
    for started, finished in db.execute(
        text(
            "SELECT started_at, finished_at FROM sync_jobs "
            "WHERE started_at IS NOT NULL AND finished_at IS NOT NULL "
            "ORDER BY id DESC LIMIT 200"
        )
    ).all():
        start_dt, end_dt = parse_dt(started), parse_dt(finished)
        if start_dt and end_dt:
            durations.append(max(0.0, (end_dt - start_dt).total_seconds()))
    avg_duration = round(sum(durations) / len(durations), 2) if durations else None

    total_records = int(
        db.execute(text("SELECT COALESCE(SUM(records_updated), 0) FROM sync_jobs")).scalar()
        or 0
    )
    active_rows = db.execute(
        text(
            f"SELECT {_job_columns(db)} FROM sync_jobs WHERE status IN "
            "('PENDING', 'RUNNING', 'CANCEL_REQUESTED') "
            "ORDER BY priority ASC, id ASC LIMIT 10"
        )
    ).mappings().all()
    failed_rows = db.execute(
        text(
            f"SELECT {_job_columns(db)} FROM sync_jobs WHERE status IN "
            "('FAILED', 'PARTIAL_SUCCESS', 'INTERRUPTED') ORDER BY id DESC LIMIT 5"
        )
    ).mappings().all()

    sources_data = data_sources.list_data_sources(db)
    from app.services import sync_workers

    workers_data = sync_workers.list_workers(db)

    stale_cutoff = current_time - timedelta(days=int(settings.SYNC_QUALITY_STALE_PRICE_DAYS))
    stale_symbols = 0
    last_price_update = None
    if table_exists(db, "stocks"):
        stale_symbols = int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM stocks WHERE current_price IS NOT NULL "
                    "AND (price_updated_at IS NULL OR price_updated_at < :cutoff)"
                ),
                {"cutoff": stale_cutoff},
            ).scalar()
            or 0
        )
        last_price_update = db.execute(
            text("SELECT MAX(price_updated_at) FROM stocks")
        ).scalar()
    open_issues = 0
    if table_exists(db, "data_quality_issues"):
        open_issues = int(
            db.execute(
                text("SELECT COUNT(*) FROM data_quality_issues WHERE status = 'OPEN'")
            ).scalar()
            or 0
        )
    warnings: list[dict[str, str]] = []
    if stale_symbols > 0:
        warnings.append(
            {
                "code": "stale_prices",
                "severity": "WARNING",
                "message": f"{stale_symbols} mã có giá quá hạn quá "
                f"{settings.SYNC_QUALITY_STALE_PRICE_DAYS} ngày.",
            }
        )
    if workers_data["total"] > 0 and workers_data["online"] == 0:
        warnings.append(
            {
                "code": "workers_offline",
                "severity": "DANGER",
                "message": "Không có Worker đồng bộ nào đang online — tác vụ sẽ nằm chờ.",
            }
        )
    if status_counts.get("FAILED", 0) > 0:
        warnings.append(
            {
                "code": "failed_jobs",
                "severity": "WARNING",
                "message": f"Có {status_counts['FAILED']} tác vụ thất bại trong lịch sử.",
            }
        )

    return {
        "generated_at": _iso(current_time),
        "counts": {
            "total": total_jobs,
            "pending": status_counts.get("PENDING", 0),
            "running": status_counts.get("RUNNING", 0)
            + status_counts.get("CANCEL_REQUESTED", 0),
            "success": status_counts.get("SUCCESS", 0),
            "partial_success": status_counts.get("PARTIAL_SUCCESS", 0),
            "failed": status_counts.get("FAILED", 0),
            "cancelled": status_counts.get("CANCELLED", 0),
            "interrupted": status_counts.get("INTERRUPTED", 0),
        },
        "last_sync_at": _iso(last_row.get("created_at")) if last_row else None,
        "last_sync": serialize_job(dict(last_row), include_params=False) if last_row else None,
        "last_success_at": (
            _iso(last_success_row.get("finished_at")) if last_success_row else None
        ),
        "last_success": (
            serialize_job(dict(last_success_row), include_params=False)
            if last_success_row
            else None
        ),
        "avg_duration_seconds": avg_duration,
        "records_updated_total": total_records,
        "active_jobs": [
            serialize_job(dict(row), include_params=False) for row in active_rows
        ],
        "recent_failures": [
            serialize_job(dict(row), include_params=False) for row in failed_rows
        ],
        "data_sources": {
            "active": sources_data["active_count"],
            "implemented": sources_data["implemented_count"],
            "total": len(sources_data["sources"]),
            "items": [
                {
                    "code": s["code"],
                    "name": s["name"],
                    "status": s["status"],
                    "enabled": s["enabled"],
                    "last_test_status": s["last_test_status"],
                    "last_success_at": s["last_success_at"],
                    "response_time_ms": s["response_time_ms"],
                    "success_rate": s["success_rate"],
                }
                for s in sources_data["sources"]
            ],
        },
        "workers": {
            "total": workers_data["total"],
            "online": workers_data["online"],
            "idle": workers_data["idle"],
            "busy": workers_data["busy"],
            "disabled": workers_data["disabled"],
            "items": workers_data["items"],
        },
        "stale_data": {
            "threshold_days": int(settings.SYNC_QUALITY_STALE_PRICE_DAYS),
            "stale_price_symbols": stale_symbols,
            "last_price_update_at": _iso(last_price_update),
        },
        "data_quality_open_issues": open_issues,
        "warnings": warnings,
    }


__all__ = [
    "cancel_job",
    "claim_job",
    "create_job",
    "find_active_overlap",
    "find_collector_queue_overlap",
    "finish_job",
    "get_dashboard",
    "get_job_detail",
    "get_job_types_catalog",
    "heartbeat_job",
    "lease_is_valid",
    "list_job_items",
    "list_job_logs",
    "list_jobs",
    "log_job",
    "prune_history",
    "read_job_checkpoint",
    "record_item_result",
    "recover_stale_jobs",
    "retry_job",
    "serialize_job",
    "set_job_progress",
    "validate_options",
]
