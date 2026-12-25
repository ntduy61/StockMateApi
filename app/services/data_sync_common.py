"""Tiện ích dùng chung cho Data Sync Management (ADMIN05B).

Chỉ gồm hàm thuần (định dạng thời gian, JSON an toàn, kiểm tra bảng/cột) —
không chứa nghiệp vụ để tránh import vòng giữa các service.
"""

from __future__ import annotations

import json
import re as _re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


def utcnow() -> datetime:
    """Thời điểm hiện tại dạng UTC naive (đúng convention lưu DB của phase này)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso_utc(value: Any) -> str | None:
    """Chuỗi ISO 8601 UTC (``...Z``) từ datetime/str lưu trong DB."""
    parsed = parse_dt(value)
    if parsed is None:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.replace(microsecond=0).isoformat() + "Z"


def parse_dt(value: Any) -> datetime | None:
    """Chuẩn hoá giá trị datetime (datetime/str từ SQLite hoặc MariaDB)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text_value = str(value).strip()
    if not text_value:
        return None
    candidate = text_value.replace("Z", "+00:00")
    # SQLite trả "YYYY-MM-DD HH:MM:SS" hoặc kèm microseconds.
    try:
        return datetime.fromisoformat(candidate)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d"):
            try:
                return datetime.strptime(text_value, fmt)
            except ValueError:
                continue
    return None


def parse_json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def dump_json(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, (dict, list, tuple)):
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


_IDENTIFIER_RE = _re.compile(r"^[A-Za-z0-9_]+$")


def _is_sqlite(db: Session) -> bool:
    try:
        return db.get_bind().dialect.name == "sqlite"
    except Exception:  # noqa: BLE001
        return False


def table_exists(db: Session, name: str) -> bool:
    """Kiểm tra bảng tồn tại bằng truy vấn thuần (không dùng reflection).

    Lưu ý: ``sqlalchemy.inspect(connection)`` có thể rollback transaction đang mở
    trên SQLite ⇒ dùng SELECT/SHOW trực tiếp để an toàn trong transaction.
    """
    if not name or not _IDENTIFIER_RE.match(str(name)):
        return False
    try:
        if _is_sqlite(db):
            row = db.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = :name"
                ),
                {"name": str(name)},
            ).first()
            return row is not None
        row = db.execute(text("SHOW TABLES LIKE :name"), {"name": str(name)}).first()
        return row is not None
    except Exception:  # noqa: BLE001 — DB lỗi ⇒ coi như chưa có bảng
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


def table_columns(db: Session, name: str) -> set[str]:
    if not name or not _IDENTIFIER_RE.match(str(name)):
        return set()
    try:
        if _is_sqlite(db):
            rows = db.execute(
                text(f"PRAGMA table_info(`{name}`)")
            ).mappings().all()
            return {str(row["name"]) for row in rows}
        rows = db.execute(text(f"SHOW COLUMNS FROM `{name}`")).all()
        return {str(row[0]) for row in rows}
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return set()


def is_mysql(db: Session) -> bool:
    try:
        return db.get_bind().dialect.name in ("mysql", "mariadb")
    except Exception:  # noqa: BLE001
        return False


def semantic_lock_name() -> str:
    return "stockmate_sync_claim"


def run_scalar(db: Session, sql: str, params: dict[str, Any] | None = None) -> Any:
    return db.execute(text(sql), params or {}).scalar()


__all__ = [
    "dump_json",
    "iso_utc",
    "is_mysql",
    "parse_dt",
    "parse_json_dict",
    "run_scalar",
    "semantic_lock_name",
    "table_columns",
    "table_exists",
    "to_float",
    "to_int",
    "utcnow",
]
