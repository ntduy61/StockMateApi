"""Quản lý nguồn dữ liệu (ADMIN05B.6–05B.7).

- Seed danh mục nguồn mặc định (idempotent) từ ``data_sync_catalog``.
- Liệt kê nguồn + capability + ưu tiên/dự phòng + tỷ lệ thành công thật.
- Cấu hình timeout/retry/delay/rate-limit/priority — **không nhận URL** từ Admin
  (endpoint nằm trong code provider ⇒ chống SSRF).
- Kiểm tra kết nối (test) qua adapter thật; không trả API key (chỉ trạng thái
  ``credential_configured``).
- ``resolve_source_chain`` cho fallback: nguồn chính → nguồn dự phòng đã bật
  (chỉ nguồn thực sự được tích hợp + có capability).
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.models import User
from app.services import data_sync_catalog as catalog
from app.services.admin_audit import (
    ACTION_DATASOURCE_PRIORITY,
    ACTION_DATASOURCE_TEST,
    ACTION_DATASOURCE_TOGGLE,
    ACTION_DATASOURCE_UPDATE,
    record_admin_audit,
)
from app.services.admin_common import AdminActionError, audited_transaction
from app.services.data_sync_common import (
    iso_utc,
    parse_dt,
    table_exists,
    utcnow,
)

logger = logging.getLogger(__name__)

STATUS_ACTIVE = "ACTIVE"
STATUS_NOT_IMPLEMENTED = "NOT_IMPLEMENTED"
STATUS_NOT_CONFIGURED = "NOT_CONFIGURED"
STATUS_DISABLED = "DISABLED"


def ensure_seeded(db: Session) -> None:
    """Bảo đảm bảng nguồn có đủ bản ghi mặc định (an toàn khi chạy nhiều lần)."""
    if not table_exists(db, "data_sources"):
        return
    has_caps = table_exists(db, "data_source_capabilities")
    has_prio = table_exists(db, "data_source_priorities")
    changed = False
    try:
        for code, meta in catalog.PROVIDER_DEFINITIONS.items():
            row = db.execute(
                text("SELECT id FROM data_sources WHERE code = :code"), {"code": code}
            ).first()
            if row is None:
                db.execute(
                    text(
                        "INSERT INTO data_sources (code, name, status, enabled, priority, "
                        "rate_limit_per_minute, timeout_seconds, retry_count, delay_ms, notes, "
                        "created_at, updated_at) VALUES (:code, :name, :status, :enabled, "
                        ":priority, :rl, :timeout, :retry, :delay, :notes, :now, :now)"
                    ),
                    {
                        "code": code,
                        "name": meta["name"],
                        "status": meta["status"],
                        "enabled": 1 if meta.get("implemented") else 0,
                        "priority": int(meta.get("priority") or 100),
                        "rl": int(meta.get("rate_limit_per_minute") or 60),
                        "timeout": int(meta.get("timeout_seconds") or 15),
                        "retry": int(meta.get("retry_count") or 2),
                        "delay": int(meta.get("delay_ms") or 200),
                        "notes": meta.get("notes"),
                        "now": utcnow(),
                    },
                )
                changed = True
                row = db.execute(
                    text("SELECT id FROM data_sources WHERE code = :code"), {"code": code}
                ).first()
            source_id = int(row[0])
            capabilities = meta.get("capabilities") or ()
            if has_caps:
                for capability in capabilities:
                    exists = db.execute(
                        text(
                            "SELECT 1 FROM data_source_capabilities "
                            "WHERE source_id = :sid AND capability = :cap"
                        ),
                        {"sid": source_id, "cap": capability},
                    ).first()
                    if exists:
                        continue
                    db.execute(
                        text(
                            "INSERT INTO data_source_capabilities "
                            "(source_id, capability, supported, status, notes) "
                            "VALUES (:sid, :cap, 1, :status, NULL)"
                        ),
                        {"sid": source_id, "cap": capability, "status": STATUS_ACTIVE},
                    )
                    changed = True
            if has_prio:
                for capability in capabilities:
                    exists = db.execute(
                        text(
                            "SELECT 1 FROM data_source_priorities "
                            "WHERE capability = :cap AND source_id = :sid"
                        ),
                        {"sid": source_id, "cap": capability},
                    ).first()
                    if exists:
                        continue
                    db.execute(
                        text(
                            "INSERT INTO data_source_priorities "
                            "(capability, source_id, priority, is_fallback, enabled) "
                            "VALUES (:cap, :sid, :priority, 0, 1)"
                        ),
                        {
                            "cap": capability,
                            "sid": source_id,
                            "priority": int(meta.get("priority") or 100),
                        },
                    )
                    changed = True
        if changed:
            db.commit()
    except IntegrityError:
        # Nhiều tiến trình seed cùng lúc — bản ghi đã tồn tại là kết quả hợp lệ.
        db.rollback()
    except SQLAlchemyError as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("Không seed được danh mục nguồn dữ liệu: %s", type(exc).__name__)

def _bool(value: Any) -> bool:
    return bool(int(value)) if value is not None else False


def _credential_configured(credential_env: Any) -> bool:
    name = str(credential_env or "").strip()
    if not name:
        return False
    return bool(os.environ.get(name))


def _serialize_source(
    row: dict[str, Any],
    capabilities: list[dict[str, Any]],
    priorities: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    total = int(row.get("total_requests") or 0)
    failed = int(row.get("failed_requests") or 0)
    success = max(0, total - failed)
    return {
        "id": int(row["id"]),
        "code": row["code"],
        "name": row["name"],
        "status": row["status"],
        "enabled": _bool(row["enabled"]),
        "implemented": catalog.is_implemented_provider(row["code"]),
        "priority": int(row.get("priority") or 100),
        "rate_limit_per_minute": int(row.get("rate_limit_per_minute") or 60),
        "timeout_seconds": int(row.get("timeout_seconds") or 15),
        "retry_count": int(row.get("retry_count") or 2),
        "delay_ms": int(row.get("delay_ms") or 200),
        "credential_env": row.get("credential_env"),
        "credential_configured": _credential_configured(row.get("credential_env")),
        "notes": row.get("notes"),
        "last_checked_at": iso_utc(row.get("last_checked_at")),
        "last_success_at": iso_utc(row.get("last_success_at")),
        "last_error_at": iso_utc(row.get("last_error_at")),
        "last_error": row.get("last_error"),
        "last_test_status": row.get("last_test_status"),
        "response_time_ms": (
            int(row["response_time_ms"])
            if row.get("response_time_ms") is not None
            else None
        ),
        "total_requests": total,
        "failed_requests": failed,
        "success_rate": round((success / total) * 100, 1) if total > 0 else None,
        "capabilities": [
            {
                "capability": cap["capability"],
                "supported": _bool(cap["supported"]),
                "status": cap["status"],
                "priority": int(
                    (priorities.get(cap["capability"]) or {}).get("priority")
                    or row.get("priority")
                    or 100
                ),
                "is_fallback": _bool(
                    (priorities.get(cap["capability"]) or {}).get("is_fallback")
                ),
            }
            for cap in capabilities
        ],
    }


def _load_sources(db: Session) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[int, list[dict[str, Any]]]]:
    rows = [
        dict(row)
        for row in db.execute(
            text(
                "SELECT id, code, name, status, enabled, priority, rate_limit_per_minute, "
                "timeout_seconds, retry_count, delay_ms, credential_env, notes, "
                "last_checked_at, last_success_at, last_error_at, last_error, "
                "last_test_status, response_time_ms, total_requests, failed_requests "
                "FROM data_sources ORDER BY priority ASC, code ASC"
            )
        ).mappings().all()
    ]
    caps_by_source: dict[int, list[dict[str, Any]]] = {}
    if table_exists(db, "data_source_capabilities"):
        for cap in db.execute(
            text(
                "SELECT source_id, capability, supported, status FROM data_source_capabilities "
                "ORDER BY capability ASC"
            )
        ).mappings().all():
            caps_by_source.setdefault(int(cap["source_id"]), []).append(dict(cap))
    priorities: list[dict[str, Any]] = []
    if table_exists(db, "data_source_priorities"):
        priorities = [
            dict(p)
            for p in db.execute(
                text(
                    "SELECT capability, source_id, priority, is_fallback, enabled "
                    "FROM data_source_priorities ORDER BY priority ASC"
                )
            ).mappings().all()
        ]
    return rows, priorities, caps_by_source


def list_data_sources(db: Session) -> dict[str, Any]:
    """Danh sách nguồn dữ liệu + capability + ưu tiên (dữ liệu thật từ DB)."""
    ensure_seeded(db)
    rows, priorities, caps_by_source = _load_sources(db)
    source_code_by_id = {int(r["id"]): r["code"] for r in rows}
    prio_map: dict[int, dict[str, dict[str, Any]]] = {}
    priority_rows: list[dict[str, Any]] = []
    for p in priorities:
        sid = int(p["source_id"])
        if sid not in source_code_by_id:
            continue
        prio_map.setdefault(sid, {})[p["capability"]] = p
        priority_rows.append(
            {
                "capability": p["capability"],
                "source_id": sid,
                "source_code": source_code_by_id[sid],
                "priority": int(p["priority"]),
                "is_fallback": _bool(p["is_fallback"]),
                "enabled": _bool(p["enabled"]),
            }
        )
    sources = [
        _serialize_source(row, caps_by_source.get(int(row["id"]), []), prio_map.get(int(row["id"]), {}))
        for row in rows
    ]
    return {
        "generated_at": iso_utc(utcnow()),
        "sources": sources,
        "priorities": priority_rows,
        "active_count": sum(1 for s in sources if s["enabled"] and s["status"] == STATUS_ACTIVE),
        "implemented_count": sum(1 for s in sources if s["implemented"]),
    }


def get_data_source(db: Session, source_id: int) -> dict[str, Any]:
    ensure_seeded(db)
    data = list_data_sources(db)
    for source in data["sources"]:
        if int(source["id"]) == int(source_id):
            source["priorities"] = [
                p for p in data["priorities"] if int(p["source_id"]) == int(source_id)
            ]
            return source
    raise AdminActionError(404, "Không tìm thấy nguồn dữ liệu.")

def _get_row(db: Session, source_id: int) -> dict[str, Any]:
    ensure_seeded(db)
    row = db.execute(
        text(
            "SELECT id, code, name, status, enabled, priority, rate_limit_per_minute, "
            "timeout_seconds, retry_count, delay_ms, notes FROM data_sources WHERE id = :id"
        ),
        {"id": int(source_id)},
    ).mappings().first()
    if row is None:
        raise AdminActionError(404, "Không tìm thấy nguồn dữ liệu.")
    return dict(row)


def update_data_source(
    db: Session,
    *,
    admin: User,
    source_id: int,
    payload: dict[str, Any],
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Cập nhật cấu hình nguồn (không nhận URL/endpoint từ Admin ⇒ chống SSRF)."""
    current = _get_row(db, source_id)
    forbidden = {"url", "endpoint", "base_url", "api_key", "credential"}
    if forbidden & set(payload.keys()):
        raise AdminActionError(422, "Không cho phép cấu hình URL/credential tùy ý qua API.")

    def _int_field(name: str, low: int, high: int, label: str) -> int:
        raw = payload.get(name, current.get(name))
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise AdminActionError(422, f"{label} phải là số nguyên.") from None
        if value < low or value > high:
            raise AdminActionError(422, f"{label} phải trong khoảng {low}..{high}.")
        return value

    timeout_seconds = _int_field("timeout_seconds", 1, 120, "Timeout")
    retry_count = _int_field("retry_count", 0, 5, "Số lần retry")
    delay_ms = _int_field("delay_ms", 0, 10_000, "Delay")
    rate_limit = _int_field("rate_limit_per_minute", 1, 600, "Rate limit")
    priority = _int_field("priority", 1, 1000, "Độ ưu tiên")
    notes = payload.get("notes", current.get("notes"))
    notes = str(notes).strip()[:255] if notes else None

    before = {
        "timeout_seconds": int(current.get("timeout_seconds") or 15),
        "retry_count": int(current.get("retry_count") or 0),
        "delay_ms": int(current.get("delay_ms") or 0),
        "rate_limit_per_minute": int(current.get("rate_limit_per_minute") or 60),
        "priority": int(current.get("priority") or 100),
        "notes": current.get("notes"),
    }
    after = {
        "timeout_seconds": timeout_seconds,
        "retry_count": retry_count,
        "delay_ms": delay_ms,
        "rate_limit_per_minute": rate_limit,
        "priority": priority,
        "notes": notes,
    }
    with audited_transaction(db):
        db.execute(
            text(
                "UPDATE data_sources SET timeout_seconds = :timeout, retry_count = :retry, "
                "delay_ms = :delay, rate_limit_per_minute = :rl, priority = :priority, "
                "notes = :notes, updated_at = :now WHERE id = :id"
            ),
            {
                "timeout": timeout_seconds,
                "retry": retry_count,
                "delay": delay_ms,
                "rl": rate_limit,
                "priority": priority,
                "notes": notes,
                "now": utcnow(),
                "id": int(source_id),
            },
        )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_DATASOURCE_UPDATE,
            target_username=f"data_source:{current['code']}",
            metadata={"source": current["code"], "before": before, "after": after},
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    return get_data_source(db, source_id)


def toggle_data_source(
    db: Session,
    *,
    admin: User,
    source_id: int,
    enabled: bool | None = None,
    ip_address: str | None = None,
) -> dict[str, Any]:
    current = _get_row(db, source_id)
    code = str(current["code"])
    if not catalog.is_implemented_provider(code):
        raise AdminActionError(
            422,
            "Nguồn chưa được tích hợp thực tế — không thể bật/tắt trong giai đoạn này.",
        )
    target = (not bool(int(current.get("enabled") or 0))) if enabled is None else bool(enabled)
    new_status = STATUS_ACTIVE if target else STATUS_DISABLED
    with audited_transaction(db):
        db.execute(
            text(
                "UPDATE data_sources SET enabled = :enabled, status = :status, "
                "updated_at = :now WHERE id = :id"
            ),
            {
                "enabled": 1 if target else 0,
                "status": new_status,
                "now": utcnow(),
                "id": int(source_id),
            },
        )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_DATASOURCE_TOGGLE,
            target_username=f"data_source:{code}",
            metadata={"source": code, "enabled": target, "status": new_status},
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    return {"ok": True, "source": get_data_source(db, source_id)}

def test_data_source(
    db: Session,
    *,
    admin: User,
    source_id: int,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Kiểm tra kết nối nguồn bằng adapter thật (ghi nhận latency/lỗi gần nhất)."""
    from app.services.data_providers.registry import get_provider

    current = _get_row(db, source_id)
    code = str(current["code"])
    provider = get_provider(code)
    if provider is None or not catalog.is_implemented_provider(code):
        raise AdminActionError(422, "Nguồn dữ liệu chưa được tích hợp — không thể kiểm tra.")

    started = time.monotonic()
    ok = False
    error: str | None = None
    try:
        ok, error = provider.test_connection(db)
    except Exception as exc:  # noqa: BLE001 — không trả chi tiết nội bộ
        ok = False
        error = f"Lỗi kết nối ({type(exc).__name__})"
    duration_ms = int(max(0.0, (time.monotonic() - started) * 1000))
    status = "OK" if ok else "FAILED"
    now = utcnow()
    error_text = (error or "")[:255] or None

    with audited_transaction(db):
        if ok:
            db.execute(
                text(
                    "UPDATE data_sources SET last_checked_at = :now, last_success_at = :now, "
                    "last_test_status = :status, response_time_ms = :ms, last_error = NULL, "
                    "total_requests = total_requests + 1, updated_at = :now WHERE id = :id"
                ),
                {"now": now, "status": status, "ms": duration_ms, "id": int(source_id)},
            )
        else:
            db.execute(
                text(
                    "UPDATE data_sources SET last_checked_at = :now, last_error_at = :now, "
                    "last_test_status = :status, response_time_ms = :ms, last_error = :err, "
                    "total_requests = total_requests + 1, "
                    "failed_requests = failed_requests + 1, updated_at = :now WHERE id = :id"
                ),
                {
                    "now": now,
                    "status": status,
                    "ms": duration_ms,
                    "err": error_text,
                    "id": int(source_id),
                },
            )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_DATASOURCE_TEST,
            target_username=f"data_source:{code}",
            metadata={"source": code, "ok": ok, "duration_ms": duration_ms},
            ip_address=ip_address,
            commit=False,
        )
        db.commit()

    return {
        "ok": ok,
        "status": status,
        "duration_ms": duration_ms,
        "error": error_text,
        "source": get_data_source(db, source_id),
    }

def set_source_priority(
    db: Session,
    *,
    admin: User,
    capability: str,
    source_code: str,
    priority: int,
    is_fallback: bool,
    enabled: bool = True,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Thiết lập nguồn ưu tiên / dự phòng cho 1 loại dữ liệu."""
    ensure_seeded(db)
    if capability not in catalog.JOB_TYPES:
        raise AdminActionError(422, "Loại dữ liệu không hợp lệ.")
    if not catalog.provider_supports(source_code, capability):
        raise AdminActionError(
            422,
            "Nguồn dữ liệu chưa hỗ trợ thực tế loại dữ liệu này — không thể đặt ưu tiên.",
        )
    try:
        priority_value = int(priority)
    except (TypeError, ValueError):
        raise AdminActionError(422, "Độ ưu tiên phải là số nguyên.") from None
    if priority_value < 1 or priority_value > 1000:
        raise AdminActionError(422, "Độ ưu tiên phải trong khoảng 1..1000.")
    row = db.execute(
        text("SELECT id FROM data_sources WHERE code = :code"), {"code": source_code}
    ).first()
    if row is None:
        raise AdminActionError(404, "Không tìm thấy nguồn dữ liệu.")
    source_id = int(row[0])
    existing = db.execute(
        text(
            "SELECT id FROM data_source_priorities "
            "WHERE capability = :cap AND source_id = :sid"
        ),
        {"cap": capability, "sid": source_id},
    ).first()
    params = {
        "cap": capability,
        "sid": source_id,
        "priority": priority_value,
        "fallback": 1 if is_fallback else 0,
        "enabled": 1 if enabled else 0,
    }
    with audited_transaction(db):
        if existing is None:
            db.execute(
                text(
                    "INSERT INTO data_source_priorities "
                    "(capability, source_id, priority, is_fallback, enabled) "
                    "VALUES (:cap, :sid, :priority, :fallback, :enabled)"
                ),
                params,
            )
        else:
            db.execute(
                text(
                    "UPDATE data_source_priorities SET priority = :priority, "
                    "is_fallback = :fallback, enabled = :enabled WHERE id = :id"
                ),
                {**params, "id": int(existing[0])},
            )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_DATASOURCE_PRIORITY,
            target_username=f"data_source:{source_code}",
            metadata={
                "capability": capability,
                "source": source_code,
                "priority": priority_value,
                "is_fallback": bool(is_fallback),
                "enabled": bool(enabled),
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()
    return {
        "ok": True,
        "capability": capability,
        "source_code": source_code,
        "priority": priority_value,
        "is_fallback": bool(is_fallback),
        "enabled": bool(enabled),
    }

def resolve_source_chain(db: Session, job_type: str, primary_code: str | None) -> list[str]:
    """Thứ tự nguồn sẽ thử cho 1 job: nguồn chính → dự phòng đã bật (có capability).

    Chỉ trả nguồn **được tích hợp thật** (``implemented=True``), đang bật và
    ``status='ACTIVE'``. Không bao giờ fallback sang nguồn chưa tích hợp.
    """
    ensure_seeded(db)
    ordered: list[str] = []
    if table_exists(db, "data_source_priorities"):
        rows = db.execute(
            text(
                "SELECT s.code FROM data_source_priorities p "
                "JOIN data_sources s ON s.id = p.source_id "
                "WHERE p.capability = :cap AND p.enabled = 1 AND s.enabled = 1 "
                "AND s.status = 'ACTIVE' "
                "ORDER BY p.is_fallback ASC, p.priority ASC, s.priority ASC, s.code ASC"
            ),
            {"cap": job_type},
        ).all()
        ordered = [str(r[0]) for r in rows]
    if not ordered:
        ordered = [
            code
            for code in (catalog.JOB_TYPES.get(job_type, {}).get("sources") or ())
            if catalog.provider_supports(code, job_type)
        ]
    enabled_codes = {
        str(r[0])
        for r in db.execute(
            text("SELECT code FROM data_sources WHERE enabled = 1 AND status = 'ACTIVE'")
        ).all()
    }
    chain = [
        code
        for code in ordered
        if catalog.is_implemented_provider(code)
        and catalog.provider_supports(code, job_type)
        and code in enabled_codes
    ]
    primary = str(primary_code or "").strip()
    if primary in chain:
        chain = [primary] + [code for code in chain if code != primary]
    return chain


def record_source_request(db: Session, source_code: str, *, failed: bool) -> None:
    """Cập nhật thống kê request thật của nguồn (gọi từ engine sau mỗi lần gọi)."""
    if not table_exists(db, "data_sources"):
        return
    try:
        if failed:
            db.execute(
                text(
                    "UPDATE data_sources SET total_requests = total_requests + 1, "
                    "failed_requests = failed_requests + 1, last_error_at = :now, "
                    "updated_at = :now WHERE code = :code"
                ),
                {"now": utcnow(), "code": source_code},
            )
        else:
            db.execute(
                text(
                    "UPDATE data_sources SET total_requests = total_requests + 1, "
                    "last_success_at = :now, updated_at = :now WHERE code = :code"
                ),
                {"now": utcnow(), "code": source_code},
            )
        db.commit()
    except SQLAlchemyError:
        db.rollback()


__all__ = [
    "ensure_seeded",
    "get_data_source",
    "list_data_sources",
    "record_source_request",
    "resolve_source_chain",
    "set_source_priority",
    "test_data_source",
    "toggle_data_source",
    "update_data_source",
]
