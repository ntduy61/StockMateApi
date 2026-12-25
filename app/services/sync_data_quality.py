"""Quản lý chất lượng dữ liệu (ADMIN05B.8).

- Kiểm tra **chỉ đọc** dữ liệu nghiệp vụ (không tự sửa/xoá bất thường).
- Ghi nhận vấn đề vào ``data_quality_issues`` (UNIQUE fingerprint — chạy lại
  không nhân bản); vấn đề không còn xuất hiện ở lần kiểm tra sau ⇒ ``RESOLVED``.
- Mỗi truy vấn có ``LIMIT`` (``SYNC_QUALITY_MAX_ISSUES_PER_CHECK``) để không
  tải cả bảng lớn vào RAM trên VPS 2GB.
- ``resync_from_issues`` tạo job đồng bộ lại đúng nhóm mã theo loại vấn đề
  (tái sử dụng job engine, không tạo tác vụ giả cho loại chưa hỗ trợ).
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.models import User
from app.services import data_sync_catalog as catalog
from app.services import sync_jobs
from app.services.admin_audit import (
    ACTION_DATAQUALITY_CHECK,
    ACTION_DATAQUALITY_RESYNC,
    record_admin_audit,
)
from app.services.admin_common import (
    DEFAULT_PAGE_SIZE,
    AdminActionError,
    audited_transaction,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.data_sync_common import (
    dump_json,
    iso_utc,
    table_columns,
    table_exists,
    to_int,
    utcnow,
)

logger = logging.getLogger(__name__)

SEVERITY_LOW = "LOW"
SEVERITY_MEDIUM = "MEDIUM"
SEVERITY_HIGH = "HIGH"
SEVERITIES = (SEVERITY_LOW, SEVERITY_MEDIUM, SEVERITY_HIGH)

ISSUE_OPEN = "OPEN"
ISSUE_RESOLVED = "RESOLVED"
ISSUE_IGNORED = "IGNORED"
ISSUE_STATUSES = (ISSUE_OPEN, ISSUE_RESOLVED, ISSUE_IGNORED)

#: Danh mục kiểm tra: mã → (nhãn, mức độ, loại dữ liệu đồng bộ lại, mô tả).
CHECKS: dict[str, dict[str, Any]] = {
    "missing_price": {
        "label": "Mã thiếu dữ liệu giá",
        "severity": SEVERITY_HIGH,
        "job_type": "prices",
    },
    "stale_price": {
        "label": "Dữ liệu giá quá hạn",
        "severity": SEVERITY_MEDIUM,
        "job_type": "prices",
    },
    "invalid_price": {
        "label": "Giá bất hợp lệ",
        "severity": SEVERITY_HIGH,
        "job_type": "prices",
    },
    "duplicate_price": {
        "label": "Dữ liệu giá trùng lặp",
        "severity": SEVERITY_MEDIUM,
        "job_type": "price_history",
    },
    "missing_financial": {
        "label": "Thiếu chỉ số tài chính",
        "severity": SEVERITY_MEDIUM,
        "job_type": "financial_indicators",
    },
    "missing_indicator": {
        "label": "Chỉ số tài chính quá cũ",
        "severity": SEVERITY_LOW,
        "job_type": "financial_indicators",
    },
    "missing_valuation": {
        "label": "Thiếu dữ liệu định giá",
        "severity": SEVERITY_MEDIUM,
        "job_type": "valuation",
    },
    "missing_profile": {
        "label": "Thiếu thông tin doanh nghiệp",
        "severity": SEVERITY_LOW,
        "job_type": "company_profile",
    },
    "unit_mismatch": {
        "label": "Nghi sai đơn vị giá",
        "severity": SEVERITY_HIGH,
        "job_type": "prices",
    },
    "missing_source": {
        "label": "Thiếu nguồn gốc/thời điểm lấy dữ liệu",
        "severity": SEVERITY_LOW,
        "job_type": "prices",
    },
    "cross_source_mismatch": {
        "label": "Không nhất quán giữa các nguồn",
        "severity": SEVERITY_MEDIUM,
        "job_type": None,
    },
}


def _fingerprint(check_code: str, symbol: str | None, key: str = "") -> str:
    raw = f"{check_code}|{symbol or ''}|{key}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _issue(symbol: str | None, message: str, *, key: str = "", details: Any = None) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "message": message,
        "key": key,
        "details": details,
    }

def _symbol_rows(db: Session, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
    try:
        return db.execute(text(sql), params or {}).all()
    except SQLAlchemyError as exc:  # noqa: BLE001 — thiếu bảng/cột ⇒ bỏ qua check
        db.rollback()
        logger.warning("Bỏ qua kiểm tra chất lượng do lỗi truy vấn: %s", type(exc).__name__)
        return []


def _collect_issues(
    db: Session,
    check_code: str,
    *,
    limit: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """Thu thập vấn đề của 1 loại kiểm tra (chỉ đọc, có LIMIT)."""
    settings = get_settings()
    if not table_exists(db, "stocks"):
        return []
    stock_columns = table_columns(db, "stocks")

    if check_code == "missing_price":
        rows = _symbol_rows(
            db,
            "SELECT symbol FROM stocks WHERE symbol IS NOT NULL "
            "AND TRIM(symbol) <> '' AND current_price IS NULL ORDER BY symbol LIMIT :limit",
            {"limit": limit},
        )
        return [_issue(r[0], "Cổ phiếu chưa có dữ liệu giá.") for r in rows]

    if check_code == "stale_price":
        time_col = "price_updated_at" if "price_updated_at" in stock_columns else "updated_at"
        if time_col not in stock_columns:
            return []
        cutoff = now - timedelta(days=int(settings.SYNC_QUALITY_STALE_PRICE_DAYS))
        rows = _symbol_rows(
            db,
            f"SELECT symbol, {time_col} FROM stocks WHERE symbol IS NOT NULL "
            "AND current_price IS NOT NULL "
            f"AND ({time_col} IS NULL OR {time_col} < :cutoff) "
            "ORDER BY symbol LIMIT :limit",
            {"cutoff": cutoff, "limit": limit},
        )
        return [
            _issue(
                str(symbol),
                f"Giá quá hạn quá {settings.SYNC_QUALITY_STALE_PRICE_DAYS} ngày.",
                details=str(value) if value is not None else "chưa có thời điểm cập nhật",
            )
            for symbol, value in rows
        ]

    if check_code == "invalid_price":
        rows = _symbol_rows(
            db,
            "SELECT symbol, current_price, reference_price, change_percent FROM stocks "
            "WHERE symbol IS NOT NULL AND ("
            "(current_price IS NOT NULL AND current_price <= 0) OR "
            "(reference_price IS NOT NULL AND reference_price < 0) OR "
            "(change_percent IS NOT NULL AND (change_percent > 100 OR change_percent < -100))) "
            "ORDER BY symbol LIMIT :limit",
            {"limit": limit},
        )
        return [
            _issue(
                str(row[0]),
                "Giá hoặc phần trăm thay đổi bất hợp lệ.",
                details=f"current={row[1]}, reference={row[2]}, change_percent={row[3]}",
            )
            for row in rows
        ]

    if check_code == "duplicate_price":
        if not table_exists(db, "stock_prices"):
            return []
        rows = _symbol_rows(
            db,
            "SELECT s.symbol, p.trading_date, COUNT(*) AS total "
            "FROM stock_prices p JOIN stocks s ON s.id = p.stock_id "
            "GROUP BY s.symbol, p.trading_date HAVING COUNT(*) > 1 "
            "ORDER BY s.symbol, p.trading_date LIMIT :limit",
            {"limit": limit},
        )
        return [
            _issue(
                str(row[0]),
                "Dữ liệu giá trùng lặp theo ngày giao dịch.",
                key=str(row[1]),
                details=f"trading_date={row[1]}, rows={row[2]}",
            )
            for row in rows
        ]

    if check_code == "missing_financial":
        if not table_exists(db, "stock_financial_metrics"):
            return []
        rows = _symbol_rows(
            db,
            "SELECT s.symbol FROM stocks s "
            "LEFT JOIN stock_financial_metrics m ON m.symbol = s.symbol "
            "WHERE s.symbol IS NOT NULL AND s.symbol <> '' AND m.id IS NULL "
            "ORDER BY s.symbol LIMIT :limit",
            {"limit": limit},
        )
        return [_issue(str(r[0]), "Chưa có chỉ số tài chính.") for r in rows]

    if check_code == "missing_indicator":
        if not table_exists(db, "stock_financial_metrics"):
            return []
        rows = _symbol_rows(
            db,
            "SELECT symbol, MAX(fiscal_year) AS latest_year FROM stock_financial_metrics "
            "WHERE symbol IS NOT NULL GROUP BY symbol ORDER BY symbol LIMIT :limit",
            {"limit": limit},
        )
        threshold = now.year - 1
        issues = []
        for symbol, latest in rows:
            try:
                year_value = int(str(latest)[:4])
            except (TypeError, ValueError):
                continue
            if year_value < threshold:
                issues.append(
                    _issue(
                        str(symbol),
                        f"Chỉ số tài chính mới nhất là năm {year_value} (quá cũ).",
                        key=str(year_value),
                    )
                )
        return issues

    if check_code == "missing_valuation":
        if not table_exists(db, "stock_valuations"):
            return []
        rows = _symbol_rows(
            db,
            "SELECT s.symbol FROM stocks s "
            "LEFT JOIN stock_valuations v ON v.stock_id = s.id "
            "WHERE s.symbol IS NOT NULL AND s.symbol <> '' AND v.id IS NULL "
            "ORDER BY s.symbol LIMIT :limit",
            {"limit": limit},
        )
        return [_issue(str(r[0]), "Chưa có dữ liệu định giá (P/E, P/B, P/S).") for r in rows]

    if check_code == "missing_profile":
        rows = _symbol_rows(
            db,
            "SELECT symbol FROM stocks WHERE symbol IS NOT NULL AND TRIM(symbol) <> '' AND "
            "(description IS NULL OR TRIM(description) = '' OR website IS NULL "
            "OR TRIM(website) = '') ORDER BY symbol LIMIT :limit",
            {"limit": limit},
        )
        return [_issue(str(r[0]), "Thiếu mô tả hoặc website doanh nghiệp.") for r in rows]

    if check_code == "unit_mismatch":
        rows = _symbol_rows(
            db,
            "SELECT symbol, current_price FROM stocks WHERE symbol IS NOT NULL "
            "AND current_price IS NOT NULL AND current_price > 0 AND current_price < 1000 "
            "ORDER BY symbol LIMIT :limit",
            {"limit": limit},
        )
        return [
            _issue(
                str(row[0]),
                "Giá hiện tại nhỏ hơn 1.000 — nghi sai đơn vị (nghìn VNĐ thay vì VNĐ).",
                details=f"current_price={row[1]}",
            )
            for row in rows
        ]

    if check_code == "missing_source":
        if "price_fetched_at" not in stock_columns:
            return []
        rows = _symbol_rows(
            db,
            "SELECT symbol FROM stocks WHERE symbol IS NOT NULL "
            "AND current_price IS NOT NULL AND price_fetched_at IS NULL "
            "ORDER BY symbol LIMIT :limit",
            {"limit": limit},
        )
        return [_issue(str(r[0]), "Thiếu thời điểm lấy giá từ nguồn.") for r in rows]

    if check_code == "cross_source_mismatch":
        # Cần >= 2 nguồn thực tế cùng capability mới so sánh được; hiện chỉ 1 nguồn.
        return []

    return []

def get_quality_summary(db: Session) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "generated_at": iso_utc(utcnow()),
        "total_open": 0,
        "by_severity": {severity: 0 for severity in SEVERITIES},
        "by_status": {status: 0 for status in ISSUE_STATUSES},
        "by_check": {},
    }
    if not table_exists(db, "data_quality_issues"):
        return summary
    for status, total in db.execute(
        text("SELECT status, COUNT(*) FROM data_quality_issues GROUP BY status")
    ).all():
        summary["by_status"][str(status)] = summary["by_status"].get(str(status), 0) + int(total)
    summary["total_open"] = int(summary["by_status"].get(ISSUE_OPEN, 0))
    for severity, total in db.execute(
        text(
            "SELECT severity, COUNT(*) FROM data_quality_issues "
            "WHERE status = 'OPEN' GROUP BY severity"
        )
    ).all():
        summary["by_severity"][str(severity)] = int(total)
    for check_code, total in db.execute(
        text(
            "SELECT check_code, COUNT(*) FROM data_quality_issues "
            "WHERE status = 'OPEN' GROUP BY check_code"
        )
    ).all():
        summary["by_check"][str(check_code)] = int(total)
    return summary


def run_data_quality_check(
    db: Session,
    *,
    admin: User | None = None,
    ip_address: str | None = None,
    now: datetime | None = None,
    should_cancel: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Chạy toàn bộ kiểm tra chất lượng (ghi nhận/khôi phục trạng thái vấn đề).

    ADMIN05C: nhận ``should_cancel`` (checkpoint của job engine) để có thể hủy/timeout
    giữa các nhóm kiểm tra khi chạy nền; mặc định ``None`` ⇒ hành vi như cũ.
    """
    if not table_exists(db, "data_quality_issues"):
        raise AdminActionError(
            503,
            "Bảng chất lượng dữ liệu chưa được khởi tạo. Hãy chạy migration 0007_data_sync_management.",
        )
    settings = get_settings()
    started = time.monotonic()
    current = (now or utcnow()).replace(tzinfo=None)
    run_id = uuid.uuid4().hex[:16]
    limit = int(settings.SYNC_QUALITY_MAX_ISSUES_PER_CHECK)
    results: list[dict[str, Any]] = []
    total_found = 0

    with audited_transaction(db):
        for check_code, meta in CHECKS.items():
            if should_cancel is not None:
                should_cancel()
            issues = _collect_issues(db, check_code, limit=limit, now=current)
            new_count = 0
            for issue in issues:
                fingerprint = _fingerprint(check_code, issue.get("symbol"), issue.get("key") or "")
                existing = db.execute(
                    text("SELECT id FROM data_quality_issues WHERE fingerprint = :fp"),
                    {"fp": fingerprint},
                ).first()
                payload = {
                    "check_code": check_code,
                    "severity": meta["severity"],
                    "symbol": (issue.get("symbol") or None),
                    "source_code": None,
                    "message": str(issue.get("message") or "")[:500],
                    "details": dump_json({"details": issue.get("details")}),
                    "fp": fingerprint,
                    "run_id": run_id,
                    "now": current,
                }
                if existing is None:
                    db.execute(
                        text(
                            "INSERT INTO data_quality_issues (check_code, severity, symbol, "
                            "source_code, message, details, fingerprint, status, check_run_id, "
                            "detected_at, last_seen_at) VALUES (:check_code, :severity, :symbol, "
                            ":source_code, :message, :details, :fp, 'OPEN', :run_id, :now, :now)"
                        ),
                        payload,
                    )
                    new_count += 1
                else:
                    db.execute(
                        text(
                            "UPDATE data_quality_issues SET severity = :severity, "
                            "message = :message, details = :details, status = 'OPEN', "
                            "resolved_at = NULL, check_run_id = :run_id, last_seen_at = :now "
                            "WHERE id = :id"
                        ),
                        {**payload, "id": int(existing[0])},
                    )
            resolve = db.execute(
                text(
                    "UPDATE data_quality_issues SET status = 'RESOLVED', resolved_at = :now "
                    "WHERE check_code = :check_code AND status = 'OPEN' "
                    "AND (check_run_id IS NULL OR check_run_id <> :run_id)"
                ),
                {"now": current, "check_code": check_code, "run_id": run_id},
            )
            results.append(
                {
                    "code": check_code,
                    "label": meta["label"],
                    "severity": meta["severity"],
                    "job_type": meta.get("job_type"),
                    "found": len(issues),
                    "new": new_count,
                    "resolved": int(resolve.rowcount or 0),
                }
            )
            total_found += len(issues)
        if admin is not None:
            record_admin_audit(
                db,
                admin=admin,
                action=ACTION_DATAQUALITY_CHECK,
                target_username="data_quality",
                metadata={
                    "run_id": run_id,
                    "total_found": total_found,
                    "checks": len(results),
                },
                ip_address=ip_address,
                commit=False,
            )
        db.commit()

    return {
        "run_id": run_id,
        "generated_at": iso_utc(current),
        "duration_seconds": round(time.monotonic() - started, 3),
        "checks": results,
        "total_found": total_found,
        "summary": get_quality_summary(db),
    }

def _like_pattern(value: str) -> str:
    escaped = str(value).replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


def list_issues(
    db: Session,
    *,
    status: str | None = ISSUE_OPEN,
    severity: str | None = None,
    check_code: str | None = None,
    symbol: str | None = None,
    source: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """Danh sách vấn đề chất lượng (lọc + phân trang server-side)."""
    if not table_exists(db, "data_quality_issues"):
        return {
            "items": [],
            "total": 0,
            "page": 1,
            "page_size": DEFAULT_PAGE_SIZE,
            "total_pages": 0,
            "summary": get_quality_summary(db),
            "checks": _checks_catalog(),
            "generated_at": iso_utc(utcnow()),
        }
    page, page_size = clamp_page(page, page_size)
    where = ["1 = 1"]
    params: dict[str, Any] = {}
    if status and status != "all":
        normalized = str(status).upper()
        if normalized not in ISSUE_STATUSES:
            raise AdminActionError(422, "Trạng thái vấn đề không hợp lệ.")
        where.append("status = :status")
        params["status"] = normalized
    if severity and severity != "all":
        normalized = str(severity).upper()
        if normalized not in SEVERITIES:
            raise AdminActionError(422, "Mức độ nghiêm trọng không hợp lệ.")
        where.append("severity = :severity")
        params["severity"] = normalized
    if check_code and check_code != "all":
        if check_code not in CHECKS:
            raise AdminActionError(422, "Loại kiểm tra không hợp lệ.")
        where.append("check_code = :check_code")
        params["check_code"] = check_code
    if symbol:
        cleaned = catalog.normalize_symbol(symbol)
        if cleaned is None:
            raise AdminActionError(422, "Mã chứng khoán không hợp lệ.")
        where.append("symbol = :symbol")
        params["symbol"] = cleaned
    if source and source != "all":
        where.append("source_code = :source")
        params["source"] = str(source)
    if date_from is not None:
        where.append("detected_at >= :date_from")
        params["date_from"] = date_from
    if date_to is not None:
        where.append("detected_at <= :date_to")
        params["date_to"] = date_to
    if search and str(search).strip():
        where.append(
            "(symbol LIKE :like ESCAPE '!' OR message LIKE :like ESCAPE '!')"
        )
        params["like"] = _like_pattern(str(search).strip()[:100])
    where_sql = " AND ".join(where)
    total = int(
        db.execute(
            text(f"SELECT COUNT(*) FROM data_quality_issues WHERE {where_sql}"), params
        ).scalar()
        or 0
    )
    rows = db.execute(
        text(
            "SELECT id, check_code, severity, symbol, source_code, message, details, status, "
            "detected_at, last_seen_at, resolved_at FROM data_quality_issues "
            f"WHERE {where_sql} ORDER BY CASE severity WHEN 'HIGH' THEN 1 "
            "WHEN 'MEDIUM' THEN 2 ELSE 3 END, id DESC LIMIT :limit OFFSET :offset"
        ),
        {**params, "limit": page_size, "offset": (page - 1) * page_size},
    ).mappings().all()
    items = [
        {
            "id": int(row["id"]),
            "check_code": row["check_code"],
            "check_label": (CHECKS.get(str(row["check_code"])) or {}).get("label", row["check_code"]),
            "job_type": (CHECKS.get(str(row["check_code"])) or {}).get("job_type"),
            "severity": row["severity"],
            "symbol": row.get("symbol"),
            "source_code": row.get("source_code"),
            "message": row["message"],
            "details": row.get("details"),
            "status": row["status"],
            "detected_at": iso_utc(row.get("detected_at")),
            "last_seen_at": iso_utc(row.get("last_seen_at")),
            "resolved_at": iso_utc(row.get("resolved_at")),
        }
        for row in rows
    ]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages(total, page_size),
        "summary": get_quality_summary(db),
        "checks": _checks_catalog(),
        "generated_at": iso_utc(utcnow()),
    }


def _checks_catalog() -> list[dict[str, Any]]:
    return [
        {
            "code": code,
            "label": meta["label"],
            "severity": meta["severity"],
            "job_type": meta.get("job_type"),
            "resync_supported": bool(
                meta.get("job_type") and catalog.is_supported_job_type(str(meta["job_type"]))
            ),
        }
        for code, meta in CHECKS.items()
    ]

def resync_from_issues(
    db: Session,
    *,
    admin: User,
    issue_ids: list[int],
    job_type_override: str | None = None,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Tạo job đồng bộ lại cho các mã thuộc danh sách vấn đề đã chọn."""
    if not issue_ids:
        raise AdminActionError(422, "Cần chọn ít nhất một vấn đề để đồng bộ lại.")
    cleaned_ids: list[int] = []
    for raw in issue_ids:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise AdminActionError(422, "Danh sách vấn đề không hợp lệ.") from None
        if value > 0 and value not in cleaned_ids:
            cleaned_ids.append(value)
    if len(cleaned_ids) > 500:
        raise AdminActionError(422, "Tối đa 500 vấn đề cho một lần đồng bộ lại.")

    override = (job_type_override or "").strip() or None
    if override and not catalog.is_supported_job_type(override):
        raise AdminActionError(422, "Loại dữ liệu đồng bộ lại không được hỗ trợ.")

    params: dict[str, Any] = {}
    marks: list[str] = []
    for index, value in enumerate(cleaned_ids):
        key = f"id{index}"
        marks.append(f":{key}")
        params[key] = value
    rows = db.execute(
        text(
            "SELECT id, check_code, symbol FROM data_quality_issues "
            f"WHERE id IN ({', '.join(marks)})"
        ),
        params,
    ).mappings().all()
    if not rows:
        raise AdminActionError(404, "Không tìm thấy vấn đề nào trong danh sách.")

    groups: dict[str, list[str]] = {}
    skipped = 0
    for row in rows:
        symbol = catalog.normalize_symbol(row.get("symbol"))
        meta = CHECKS.get(str(row.get("check_code"))) or {}
        target_type = override or meta.get("job_type")
        if not symbol or not target_type or not catalog.is_supported_job_type(str(target_type)):
            skipped += 1
            continue
        bucket = groups.setdefault(str(target_type), [])
        if symbol not in bucket:
            bucket.append(symbol)

    jobs: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for job_type, symbols in groups.items():
        try:
            job = sync_jobs.create_job(
                db,
                job_type=job_type,
                scope_type="symbols",
                symbols=sorted(symbols),
                options={"only_new": False, "force_resync": True},
                admin=admin,
                audit_action=ACTION_DATAQUALITY_RESYNC,
                ip_address=ip_address,
                check_cron=True,
            )
            jobs.append(job)
        except AdminActionError as exc:
            errors.append({"job_type": job_type, "symbols": sorted(symbols), "detail": exc.detail})

    return {
        "ok": not errors,
        "jobs": jobs,
        "jobs_created": len(jobs),
        "groups": [
            {"job_type": job_type, "symbols": sorted(symbols)}
            for job_type, symbols in groups.items()
        ],
        "skipped_issues": skipped,
        "errors": errors,
    }


__all__ = [
    "CHECKS",
    "ISSUE_STATUSES",
    "SEVERITIES",
    "get_quality_summary",
    "list_issues",
    "resync_from_issues",
    "run_data_quality_check",
]
