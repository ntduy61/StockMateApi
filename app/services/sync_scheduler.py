"""Sync Scheduler — lịch đồng bộ tự động (ADMIN05B.5).

- Cron 5 trường (phút giờ ngày-trong-tháng tháng thứ) thuần stdlib, không thêm
  dependency nặng (VPS 2GB). Múi giờ mặc định **Asia/Ho_Chi_Minh**.
- ``next_run_at`` lưu UTC naive (giống ``sync_jobs``); tính theo múi giờ của lịch.
- **Chống tạo trùng**: (1) cập nhật slot nguyên tử ``UPDATE ... WHERE
  next_run_at <= :now`` ⇒ nhiều instance không chạy cùng slot; (2) job engine
  từ chối job trùng loại + phạm vi đang hoạt động (``active_dedupe_key``).
- Không chạy nhanh hơn ``SYNC_SCHEDULE_MIN_INTERVAL_MINUTES`` để bảo vệ VPS.
- Không đụng tới cron production hiện có: scheduler tự kiểm tra xung đột qua
  ``sync_logs`` (xem ``sync_jobs.CRON_CONFLICT_TASKS``).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.models import User
from app.services import data_sync_catalog as catalog
from app.services import sync_jobs
from app.services.admin_audit import (
    ACTION_SYNC_SCHEDULE_CREATE,
    ACTION_SYNC_SCHEDULE_RUN,
    ACTION_SYNC_SCHEDULE_TOGGLE,
    ACTION_SYNC_SCHEDULE_UPDATE,
    record_admin_audit,
)
from app.services.admin_common import AdminActionError, audited_transaction
from app.services.data_sync_common import (
    dump_json,
    iso_utc,
    parse_dt,
    parse_json_dict,
    to_int,
    utcnow,
)

logger = logging.getLogger(__name__)

_CRON_RANGES = (
    (0, 59),  # minute
    (0, 23),  # hour
    (1, 31),  # day of month
    (1, 12),  # month
    (0, 6),  # day of week (0 = Chủ nhật)
)

FALLBACK_TZ_OFFSETS: dict[str, int] = {
    "Asia/Ho_Chi_Minh": 7,
    "Asia/Saigon": 7,
}

_SCHEDULE_COLUMNS = (
    "id, name, job_type, source_code, scope_type, scope_value, params, cron_expression, "
    "timezone, enabled, priority, last_run_at, last_job_id, last_status, last_error, "
    "next_run_at, created_by, created_by_username, created_at, updated_at"
)


def resolve_timezone(name: str | None = None) -> tzinfo:
    """Múi giờ theo tên IANA; có fallback cố định +07 cho Asia/Ho_Chi_Minh."""
    settings = get_settings()
    tz_name = str(name or settings.SYNC_SCHEDULER_TIMEZONE or "Asia/Ho_Chi_Minh").strip()
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 — Windows/container thiếu tzdata
        offset = FALLBACK_TZ_OFFSETS.get(tz_name)
        if offset is None:
            raise ValueError(f"Múi giờ không hợp lệ hoặc thiếu tzdata: {tz_name}") from None
        return timezone(timedelta(hours=offset))


def _parse_field(part: str, low: int, high: int, allow_seven: bool = False) -> set[int]:
    values: set[int] = set()
    for token in part.split(","):
        token = token.strip()
        if not token:
            raise ValueError("Cron expression có trường rỗng.")
        step = 1
        if "/" in token:
            base, step_raw = token.split("/", 1)
            if not step_raw.isdigit() or int(step_raw) <= 0:
                raise ValueError("Bước nhảy trong cron phải là số dương.")
            step = int(step_raw)
            token = base or "*"
        if token == "*":
            start, end = low, high
        elif "-" in token:
            start_raw, end_raw = token.split("-", 1)
            if not start_raw.isdigit() or not end_raw.isdigit():
                raise ValueError("Khoảng giá trị cron không hợp lệ.")
            start, end = int(start_raw), int(end_raw)
        else:
            if not token.isdigit():
                raise ValueError("Giá trị cron không hợp lệ.")
            start = end = int(token)
        if allow_seven and end == 7:
            end = 7
        if start > end:
            raise ValueError("Khoảng giá trị cron ngược (start > end).")
        if start < low or end > (7 if allow_seven else high):
            raise ValueError("Giá trị cron vượt miền cho phép.")
        for value in range(start, end + 1, step):
            values.add(0 if (allow_seven and value == 7) else value)
    return values


def parse_cron(expression: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """Tách cron 5 trường thành tập giá trị hợp lệ (ném ``ValueError`` nếu sai)."""
    fields = str(expression or "").strip().split()
    if len(fields) != 5:
        raise ValueError(
            "Cron expression phải có 5 trường: phút giờ ngày-trong-tháng tháng thứ."
        )
    parsed = []
    for index, (field, (low, high)) in enumerate(zip(fields, _CRON_RANGES)):
        parsed.append(_parse_field(field, low, high, allow_seven=index == 4))
    return tuple(parsed)  # type: ignore[return-value]


def validate_cron(expression: str) -> str:
    """Chuẩn hoá + validate cron; trả chuỗi 5 trường đã gọn khoảng trắng."""
    parse_cron(expression)
    return " ".join(str(expression or "").strip().split())


def cron_matches(expression: str, dt: datetime) -> bool:
    minute, hour, dom, month, dow = parse_cron(expression)
    # Python weekday(): Thứ 2 = 0 … Chủ nhật = 6 ⇒ đổi sang 0 = Chủ nhật.
    weekday = (dt.weekday() + 1) % 7
    return (
        dt.minute in minute
        and dt.hour in hour
        and dt.day in dom
        and dt.month in month
        and weekday in dow
    )

def next_run(
    expression: str,
    after: datetime,
    tz: tzinfo | None = None,
    *,
    max_days: int = 400,
) -> datetime:
    """Thời điểm chạy kế tiếp (aware, theo ``tz``) sau ``after`` (độ chính xác phút)."""
    minute, hour, dom, month, dow = parse_cron(expression)
    zone = tz or resolve_timezone()
    local = after.astimezone(zone) if after.tzinfo else after.replace(tzinfo=zone)
    candidate = local.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = candidate + timedelta(days=max_days)
    while candidate <= limit:
        weekday = (candidate.weekday() + 1) % 7
        if candidate.month not in month or candidate.day not in dom or weekday not in dow:
            candidate = (candidate + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if candidate.hour not in hour:
            candidate = (candidate + timedelta(hours=1)).replace(minute=0)
            continue
        if candidate.minute not in minute:
            candidate = candidate + timedelta(minutes=1)
            continue
        return candidate
    raise ValueError("Không tìm được lần chạy kế tiếp trong 400 ngày — kiểm tra cron.")


def _to_utc_naive(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _next_run_utc(expression: str, tz_name: str, *, after_utc: datetime | None = None) -> datetime:
    zone = resolve_timezone(tz_name)
    base = after_utc or utcnow()
    aware_base = base.replace(tzinfo=timezone.utc)
    upcoming = next_run(expression, aware_base, zone)
    return _to_utc_naive(upcoming) or utcnow()


def _has_min_gap(expression: str, tz_name: str, *, min_minutes: int, after_utc: datetime) -> bool:
    if min_minutes <= 0:
        return True
    zone = resolve_timezone(tz_name)
    aware_base = after_utc.replace(tzinfo=timezone.utc)
    first = next_run(expression, aware_base, zone)
    second = next_run(expression, first, zone)
    return (second - first) >= timedelta(minutes=min_minutes)


def serialize_schedule(row: dict[str, Any]) -> dict[str, Any]:
    params = parse_json_dict(row.get("params"))
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "job_type": row["job_type"],
        "job_label": catalog.job_type_label(str(row["job_type"])),
        "source_code": row["source_code"],
        "scope_type": row["scope_type"],
        "scope_value": row.get("scope_value"),
        "params": params,
        "cron_expression": row["cron_expression"],
        "timezone": row["timezone"],
        "enabled": bool(to_int(row.get("enabled"), 1)),
        "priority": to_int(row.get("priority"), 100),
        "last_run_at": iso_utc(row.get("last_run_at")),
        "last_job_id": row.get("last_job_id"),
        "last_status": row.get("last_status"),
        "last_error": row.get("last_error"),
        "next_run_at": iso_utc(row.get("next_run_at")),
        "created_by_username": row.get("created_by_username"),
        "created_at": iso_utc(row.get("created_at")),
        "updated_at": iso_utc(row.get("updated_at")),
    }


def _fetch_schedule(db: Session, schedule_id: int) -> dict[str, Any]:
    row = db.execute(
        text(f"SELECT {_SCHEDULE_COLUMNS} FROM sync_schedules WHERE id = :id"),
        {"id": int(schedule_id)},
    ).mappings().first()
    if row is None:
        raise AdminActionError(404, "Không tìm thấy lịch đồng bộ.")
    return dict(row)

def _validate_schedule_fields(
    db: Session,
    payload: dict[str, Any],
    *,
    existing: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    raw = dict(payload or {})

    name = raw.get("name", existing["name"] if existing else "")
    name = str(name or "").strip()
    if not name or len(name) > 100:
        raise AdminActionError(422, "Tên lịch phải từ 1 đến 100 ký tự.")

    job_type = str(raw.get("job_type", existing["job_type"] if existing else "") or "")
    meta = catalog.JOB_TYPES.get(job_type)
    if meta is None or not meta.get("supported"):
        raise AdminActionError(422, "Loại dữ liệu đồng bộ không hợp lệ hoặc chưa hỗ trợ.")

    scope_type = str(raw.get("scope_type", existing["scope_type"] if existing else "all") or "all")
    raw_symbols = raw.get("symbols")
    if raw_symbols is None and existing and existing["scope_type"] in ("symbol", "symbols"):
        raw_symbols = [s for s in str(existing.get("scope_value") or "").split(",") if s]
    exchange = raw.get("exchange")
    if exchange is None and existing and existing["scope_type"] == "exchange":
        exchange = existing.get("scope_value")
    try:
        scope_type, scope_value, _symbols = catalog.validate_scope(
            job_type,
            scope_type,
            symbols=list(raw_symbols) if raw_symbols is not None else None,
            exchange=exchange,
        )
    except ValueError as exc:
        raise AdminActionError(422, str(exc)) from None

    merged_options: dict[str, Any] = {}
    if existing:
        merged_options.update(parse_json_dict(existing.get("params")))
    nested = raw.get("options")
    if isinstance(nested, dict):
        merged_options.update(nested)
    for key in (
        "only_new",
        "force_resync",
        "delay_ms",
        "retries",
        "retry_count",
        "timeout_seconds",
        "priority",
        "pages",
        "page_size",
    ):
        if key in raw and raw[key] is not None:
            merged_options[key] = raw[key]
    if "retry_count" in merged_options:
        merged_options["retries"] = merged_options.pop("retry_count")
    # Mặc định "chỉ cập nhật dữ liệu mới" nếu không khai báo gì.
    merged_options.setdefault("only_new", True)
    merged_options.setdefault("force_resync", False)
    try:
        options = sync_jobs.validate_options(job_type, merged_options)
    except ValueError as exc:
        raise AdminActionError(422, str(exc)) from None

    source_code = str(raw.get("source_code", existing["source_code"] if existing else "") or "")
    source = sync_jobs._resolve_source(db, job_type, source_code or None)

    cron_raw = raw.get("cron_expression", existing["cron_expression"] if existing else "")
    try:
        cron_expression = validate_cron(str(cron_raw or ""))
    except ValueError as exc:
        raise AdminActionError(422, f"Cron expression không hợp lệ: {exc}") from None

    tz_name = str(
        raw.get("timezone")
        or (existing["timezone"] if existing else None)
        or settings.SYNC_SCHEDULER_TIMEZONE
        or "Asia/Ho_Chi_Minh"
    ).strip()
    try:
        resolve_timezone(tz_name)
    except ValueError as exc:
        raise AdminActionError(422, str(exc)) from None

    base = (now_utc or utcnow()).replace(tzinfo=None)
    try:
        gap_ok = _has_min_gap(
            cron_expression,
            tz_name,
            min_minutes=int(settings.SYNC_SCHEDULE_MIN_INTERVAL_MINUTES),
            after_utc=base,
        )
    except ValueError as exc:
        raise AdminActionError(422, str(exc)) from None
    if not gap_ok:
        raise AdminActionError(
            422,
            "Tần suất lịch quá dày. Tối thiểu "
            f"{settings.SYNC_SCHEDULE_MIN_INTERVAL_MINUTES} phút giữa 2 lần chạy.",
        )

    enabled = raw.get("enabled", existing["enabled"] if existing else True)
    stored_scope = scope_value if len(scope_value) <= 255 else scope_value[:250] + "…"
    return {
        "name": name,
        "job_type": job_type,
        "source_code": source,
        "scope_type": scope_type,
        "scope_value": stored_scope,
        "params": dump_json(options),
        "cron_expression": cron_expression,
        "timezone": tz_name,
        "enabled": bool(to_int(enabled, 1)),
        "priority": int(options.get("priority") or 100),
        "next_run_at": _next_run_utc(cron_expression, tz_name, after_utc=base),
    }

def list_schedules(db: Session) -> dict[str, Any]:
    from app.services.data_sync_common import table_exists

    if not table_exists(db, "sync_schedules"):
        raise AdminActionError(
            503,
            "Bảng lịch đồng bộ chưa được khởi tạo. Hãy chạy migration 0007_data_sync_management.",
        )
    rows = db.execute(
        text(f"SELECT {_SCHEDULE_COLUMNS} FROM sync_schedules ORDER BY id DESC")
    ).mappings().all()
    schedules = [serialize_schedule(dict(row)) for row in rows]
    return {
        "schedules": schedules,
        "total": len(schedules),
        "enabled": sum(1 for item in schedules if item["enabled"]),
        "generated_at": iso_utc(utcnow()),
    }


def create_schedule(
    db: Session,
    *,
    admin: User,
    payload: dict[str, Any],
    ip_address: str | None = None,
) -> dict[str, Any]:
    fields = _validate_schedule_fields(db, payload)
    now = utcnow()
    try:
        with audited_transaction(db):
            result = db.execute(
                text(
                    "INSERT INTO sync_schedules (name, job_type, source_code, scope_type, "
                    "scope_value, params, cron_expression, timezone, enabled, priority, "
                    "next_run_at, created_by, created_by_username, created_at, updated_at) "
                    "VALUES (:name, :job_type, :source_code, :scope_type, :scope_value, "
                    ":params, :cron_expression, :timezone, :enabled, :priority, :next_run_at, "
                    ":created_by, :created_by_username, :now, :now)"
                ),
                {
                    **fields,
                    "enabled": 1 if fields["enabled"] else 0,
                    "created_by": int(admin.id),
                    "created_by_username": getattr(admin, "username", None),
                    "now": now,
                },
            )
            schedule_id = int(result.lastrowid)
            record_admin_audit(
                db,
                admin=admin,
                action=ACTION_SYNC_SCHEDULE_CREATE,
                target_username=f"sync_schedule:{schedule_id}",
                metadata={
                    "schedule_id": schedule_id,
                    "name": fields["name"],
                    "job_type": fields["job_type"],
                    "source": fields["source_code"],
                    "cron_expression": fields["cron_expression"],
                    "timezone": fields["timezone"],
                    "enabled": fields["enabled"],
                },
                ip_address=ip_address,
                commit=False,
            )
            db.commit()
    except IntegrityError:
        db.rollback()
        raise AdminActionError(409, "Lịch đồng bộ bị trùng — vui lòng kiểm tra lại.") from None
    return {"ok": True, "schedule": serialize_schedule(_fetch_schedule(db, schedule_id))}


def update_schedule(
    db: Session,
    *,
    admin: User,
    schedule_id: int,
    payload: dict[str, Any],
    ip_address: str | None = None,
) -> dict[str, Any]:
    existing = _fetch_schedule(db, schedule_id)
    fields = _validate_schedule_fields(db, payload, existing=existing)
    now = utcnow()
    with audited_transaction(db):
        db.execute(
            text(
                "UPDATE sync_schedules SET name = :name, job_type = :job_type, "
                "source_code = :source_code, scope_type = :scope_type, "
                "scope_value = :scope_value, params = :params, "
                "cron_expression = :cron_expression, timezone = :timezone, "
                "enabled = :enabled, priority = :priority, next_run_at = :next_run_at, "
                "updated_at = :now WHERE id = :id"
            ),
            {
                **fields,
                "enabled": 1 if fields["enabled"] else 0,
                "now": now,
                "id": int(schedule_id),
            },
        )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_SYNC_SCHEDULE_UPDATE,
            target_username=f"sync_schedule:{schedule_id}",
            metadata={
                "schedule_id": int(schedule_id),
                "name": fields["name"],
                "job_type": fields["job_type"],
                "cron_expression": fields["cron_expression"],
                "enabled": fields["enabled"],
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    return {"ok": True, "schedule": serialize_schedule(_fetch_schedule(db, schedule_id))}


def toggle_schedule(
    db: Session,
    *,
    admin: User,
    schedule_id: int,
    enabled: bool | None = None,
    ip_address: str | None = None,
) -> dict[str, Any]:
    existing = _fetch_schedule(db, schedule_id)
    target = (not bool(to_int(existing.get("enabled"), 1))) if enabled is None else bool(enabled)
    now = utcnow()
    next_run_at = existing.get("next_run_at")
    if target:
        next_run_at = _next_run_utc(str(existing["cron_expression"]), str(existing["timezone"]))
    with audited_transaction(db):
        db.execute(
            text(
                "UPDATE sync_schedules SET enabled = :enabled, next_run_at = :next_run_at, "
                "updated_at = :now WHERE id = :id"
            ),
            {
                "enabled": 1 if target else 0,
                "next_run_at": next_run_at,
                "now": now,
                "id": int(schedule_id),
            },
        )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_SYNC_SCHEDULE_TOGGLE,
            target_username=f"sync_schedule:{schedule_id}",
            metadata={"schedule_id": int(schedule_id), "enabled": target},
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    return {"ok": True, "schedule": serialize_schedule(_fetch_schedule(db, schedule_id))}

def _job_scope_kwargs(schedule: dict[str, Any]) -> dict[str, Any]:
    scope_type = str(schedule.get("scope_type") or "all")
    scope_value = str(schedule.get("scope_value") or "")
    kwargs: dict[str, Any] = {"scope_type": scope_type}
    if scope_type in ("symbol", "symbols"):
        kwargs["symbols"] = [item for item in scope_value.split(",") if item]
    elif scope_type == "exchange":
        kwargs["exchange"] = scope_value
    return kwargs


def run_schedule_now(
    db: Session,
    *,
    admin: User,
    schedule_id: int,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Chạy ngay 1 lịch (tạo job PENDING; chống trùng qua job engine)."""
    schedule = _fetch_schedule(db, schedule_id)
    job = sync_jobs.create_job(
        db,
        job_type=str(schedule["job_type"]),
        source_code=str(schedule["source_code"]),
        options=parse_json_dict(schedule.get("params")),
        admin=admin,
        schedule_id=int(schedule_id),
        confirm_all=True,
        audit_action=ACTION_SYNC_SCHEDULE_RUN,
        ip_address=ip_address,
        check_cron=True,
    )
    now = utcnow()
    db.execute(
        text(
            "UPDATE sync_schedules SET last_run_at = :now, last_job_id = :job_id, "
            "last_status = 'PENDING', last_error = NULL, updated_at = :now WHERE id = :id"
        ),
        {"now": now, "job_id": int(job["id"]), "id": int(schedule_id)},
    )
    db.commit()
    return {
        "ok": True,
        "schedule": serialize_schedule(_fetch_schedule(db, schedule_id)),
        "job": job,
    }


def run_due_schedules(
    db: Session,
    *,
    now: datetime | None = None,
    max_schedules: int = 5,
) -> list[dict[str, Any]]:
    """Tạo job cho các lịch đến hạn (mỗi slot chỉ 1 instance thắng nhờ UPDATE điều kiện)."""
    from app.services.data_sync_common import table_exists

    if not table_exists(db, "sync_schedules"):
        return []
    current_time = (now or utcnow()).replace(tzinfo=None)
    due_rows = db.execute(
        text(
            f"SELECT {_SCHEDULE_COLUMNS} FROM sync_schedules "
            "WHERE enabled = 1 AND (next_run_at IS NULL OR next_run_at <= :now) "
            "ORDER BY next_run_at IS NULL, next_run_at ASC, id ASC LIMIT :limit"
        ),
        {"now": current_time, "limit": max(1, int(max_schedules))},
    ).mappings().all()
    results: list[dict[str, Any]] = []
    for row in due_rows:
        schedule = dict(row)
        schedule_id = int(schedule["id"])
        try:
            upcoming = _next_run_utc(
                str(schedule["cron_expression"]),
                str(schedule["timezone"]),
                after_utc=current_time,
            )
        except ValueError as exc:
            db.execute(
                text(
                    "UPDATE sync_schedules SET last_status = 'FAILED', last_error = :err, "
                    "next_run_at = NULL, updated_at = :now WHERE id = :id"
                ),
                {"err": str(exc)[:255], "now": current_time, "id": schedule_id},
            )
            db.commit()
            results.append({"schedule_id": schedule_id, "job_id": None, "status": "FAILED"})
            continue

        claim = db.execute(
            text(
                "UPDATE sync_schedules SET next_run_at = :next, last_run_at = :now, "
                "last_status = 'RUNNING', last_error = NULL, updated_at = :now "
                "WHERE id = :id AND enabled = 1 "
                "AND (next_run_at IS NULL OR next_run_at <= :now)"
            ),
            {"next": upcoming, "now": current_time, "id": schedule_id},
        )
        if int(claim.rowcount or 0) != 1:
            db.rollback()
            continue
        db.commit()

        try:
            job = sync_jobs.create_job(
                db,
                job_type=str(schedule["job_type"]),
                source_code=str(schedule["source_code"]),
                options=parse_json_dict(schedule.get("params")),
                created_by_username="scheduler",
                schedule_id=schedule_id,
                confirm_all=True,
                check_cron=True,
                **_job_scope_kwargs(schedule),
            )
        except AdminActionError as exc:
            db.rollback()
            db.execute(
                text(
                    "UPDATE sync_schedules SET last_status = :status, last_error = :err, "
                    "updated_at = :now WHERE id = :id"
                ),
                {
                    "status": "SKIPPED" if exc.status_code == 409 else "FAILED",
                    "err": str(exc.detail)[:255],
                    "now": current_time,
                    "id": schedule_id,
                },
            )
            db.commit()
            results.append(
                {
                    "schedule_id": schedule_id,
                    "job_id": None,
                    "status": "SKIPPED" if exc.status_code == 409 else "FAILED",
                    "detail": exc.detail,
                }
            )
            continue

        db.execute(
            text(
                "UPDATE sync_schedules SET last_job_id = :job_id, last_status = 'PENDING', "
                "updated_at = :now WHERE id = :id"
            ),
            {"job_id": int(job["id"]), "now": current_time, "id": schedule_id},
        )
        db.commit()
        results.append(
            {"schedule_id": schedule_id, "job_id": int(job["id"]), "status": "CREATED"}
        )
    return results


__all__ = [
    "cron_matches",
    "create_schedule",
    "list_schedules",
    "next_run",
    "parse_cron",
    "resolve_timezone",
    "run_due_schedules",
    "run_schedule_now",
    "serialize_schedule",
    "toggle_schedule",
    "update_schedule",
    "validate_cron",
]