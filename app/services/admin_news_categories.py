"""Quản lý danh mục tin tức (ADMIN04 / TASK 02).

- Danh sách danh mục thật từ bảng ``news_categories`` (kèm số tin trong mỗi
  danh mục).
- Tạo mới / chỉnh sửa tên, slug, mô tả và **trạng thái hiển thị** (``is_active``)
  — đây là cột trạng thái duy nhất có trong schema (bảng ``news`` **không** có
  cột trạng thái nên không hỗ trợ ẩn/hiện từng tin).
- **Không xóa cứng**: không có endpoint DELETE; muốn ẩn thì đặt ``is_active=0``.
- Bộ thu thập tin (``sync_news``) chỉ đọc danh mục ``is_active = 1`` ⇒ tắt danh
  mục sẽ khiến lần đồng bộ sau báo thiếu danh mục (cần bật lại trước khi sync).
- **Audit bắt buộc cùng transaction** (ADMIN03/TASK 00): audit lỗi ⇒ rollback + 503.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.services.admin_audit import (
    ACTION_NEWS_CATEGORY_CREATE,
    ACTION_NEWS_CATEGORY_UPDATE,
    record_admin_audit,
)
from app.services.admin_common import AdminActionError, audited_transaction
from app.services.admin_dashboard import iso_datetime

logger = logging.getLogger(__name__)

#: Trường được phép sửa.
UPDATABLE_FIELDS = ("name", "slug", "description", "is_active")
FIELD_MAX_LENGTHS = {"name": 100, "slug": 120, "description": 500}
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def slugify(value: str) -> str:
    """Sinh slug ASCII từ tên tiếng Việt (``Trả cổ tức`` → ``tra-co-tuc``)."""
    text_value = unicodedata.normalize("NFD", str(value or ""))
    text_value = "".join(ch for ch in text_value if unicodedata.category(ch) != "Mn")
    text_value = text_value.replace("đ", "d").replace("Đ", "D").lower()
    text_value = re.sub(r"[^a-z0-9]+", "-", text_value)
    text_value = re.sub(r"-{2,}", "-", text_value).strip("-")
    return text_value[: FIELD_MAX_LENGTHS["slug"]]


def _serialize(row: Any) -> dict[str, Any]:
    news_count = row["news_count"] if "news_count" in row.keys() else None
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "slug": row["slug"],
        "description": row["description"],
        "is_active": bool(row["is_active"]),
        "created_at": iso_datetime(row["created_at"]),
        "news_count": int(news_count) if news_count is not None else 0,
    }


def _fetch_category(db: Session, category_id: int) -> Any:
    row = (
        db.execute(
            text(
                "SELECT c.id, c.name, c.slug, c.description, c.is_active, "
                "c.created_at, "
                "(SELECT COUNT(*) FROM news n WHERE n.category_id = c.id) "
                "AS news_count "
                "FROM news_categories c WHERE c.id = :category_id LIMIT 1"
            ),
            {"category_id": int(category_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise AdminActionError(404, "Không tìm thấy danh mục tin.")
    return row


def list_admin_news_categories(
    db: Session, *, include_inactive: bool = True
) -> dict[str, Any]:
    """Danh sách danh mục tin kèm số tin đang thuộc danh mục."""
    where_sql = "" if include_inactive else "WHERE c.is_active = 1 "
    try:
        rows = (
            db.execute(
                text(
                    "SELECT c.id, c.name, c.slug, c.description, c.is_active, "
                    "c.created_at, "
                    "(SELECT COUNT(*) FROM news n WHERE n.category_id = c.id) "
                    "AS news_count "
                    f"FROM news_categories c {where_sql}ORDER BY c.id ASC"
                )
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được bảng news_categories")
        raise AdminActionError(503, "Không đọc được danh mục tin từ cơ sở dữ liệu.")
    items = [_serialize(row) for row in rows]
    return {
        "items": items,
        "total": len(items),
        "active": sum(1 for item in items if item["is_active"]),
        "filters": {"include_inactive": bool(include_inactive)},
    }


def _normalize_category_field(field: str, raw: Any) -> Any:
    """Chuẩn hoá + kiểm tra 1 trường danh mục (lỗi ⇒ 400, không ghi DB)."""
    if field == "is_active":
        if isinstance(raw, bool):
            return raw
        if raw in (0, 1, "0", "1", "true", "false", "True", "False"):
            return str(raw).lower() in {"1", "true"}
        raise AdminActionError(400, "Trạng thái danh mục không hợp lệ.")

    if field == "slug":
        if raw is None or str(raw).strip() == "":
            return None
        value = str(raw).strip().lower()
        if len(value) > FIELD_MAX_LENGTHS["slug"]:
            raise AdminActionError(400, "Slug tối đa 120 ký tự.")
        if not _SLUG_RE.match(value):
            raise AdminActionError(
                400, "Slug chỉ gồm chữ thường, số và dấu gạch ngang (vd tra-co-tuc)."
            )
        return value

    max_length = FIELD_MAX_LENGTHS[field]
    if raw is None:
        if field == "name":
            raise AdminActionError(400, "Tên danh mục không được để trống.")
        return None
    value = str(raw).strip()
    if not value:
        if field == "name":
            raise AdminActionError(400, "Tên danh mục không được để trống.")
        return None
    if len(value) > max_length:
        raise AdminActionError(400, f"Trường {field} tối đa {max_length} ký tự.")
    return value


def _slug_taken(db: Session, slug: str, *, exclude_id: int | None = None) -> bool:
    params: dict[str, Any] = {"slug": slug}
    sql = "SELECT id FROM news_categories WHERE slug = :slug"
    if exclude_id is not None:
        sql += " AND id <> :exclude_id"
        params["exclude_id"] = int(exclude_id)
    return db.execute(text(sql + " LIMIT 1"), params).first() is not None


def create_admin_news_category(
    db: Session,
    *,
    admin: Any,
    fields: dict[str, Any],
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Tạo danh mục tin mới (audit bắt buộc cùng transaction)."""
    payload = fields or {}
    name = str(_normalize_category_field("name", payload.get("name")))
    slug = _normalize_category_field("slug", payload.get("slug"))
    if not slug:
        slug = slugify(name)
    if not slug:
        raise AdminActionError(400, "Không sinh được slug từ tên danh mục.")
    description = _normalize_category_field("description", payload.get("description"))
    raw_active = payload.get("is_active")
    is_active = (
        True
        if raw_active is None
        else bool(_normalize_category_field("is_active", raw_active))
    )

    if _slug_taken(db, slug):
        raise AdminActionError(409, f"Slug '{slug}' đã được dùng cho danh mục khác.")

    with audited_transaction(db):
        try:
            result = db.execute(
                text(
                    "INSERT INTO news_categories (name, slug, description, is_active) "
                    "VALUES (:name, :slug, :description, :is_active)"
                ),
                {
                    "name": name,
                    "slug": slug,
                    "description": description,
                    "is_active": 1 if is_active else 0,
                },
            )
            category_id = int(result.lastrowid)
        except IntegrityError:
            db.rollback()
            raise AdminActionError(409, f"Slug '{slug}' đã được dùng cho danh mục khác.")
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_NEWS_CATEGORY_CREATE,
            target_username=f"category:{slug}"[:50],
            metadata={
                "category_id": category_id,
                "name": name,
                "slug": slug,
                "is_active": is_active,
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()

    return {
        "category": _serialize(_fetch_category(db, category_id)),
        "changed": True,
        "action": ACTION_NEWS_CATEGORY_CREATE,
    }


def update_admin_news_category(
    db: Session,
    *,
    admin: Any,
    category_id: int,
    fields: dict[str, Any],
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Sửa danh mục tin (kể cả bật/tắt hiển thị ``is_active``).

    Idempotent: không có thay đổi ⇒ ``changed=False`` và không ghi audit.
    """
    row = _fetch_category(db, category_id)
    changes: dict[str, dict[str, Any]] = {}
    updates: list[str] = []
    params: dict[str, Any] = {"category_id": int(category_id)}

    for field, raw in (fields or {}).items():
        if field not in UPDATABLE_FIELDS:
            continue
        new_value = _normalize_category_field(field, raw)
        current = row[field]
        if field == "is_active":
            current_value: Any = bool(current)
            compared_new: Any = bool(new_value)
        else:
            current_value = current
            compared_new = new_value
        if current_value == compared_new:
            continue
        if field == "is_active" and new_value is None:
            continue
        if field == "slug" and not new_value:
            continue  # Không cho xóa slug (cột UNIQUE + bộ thu thập dựa vào slug)
        changes[field] = {"from": current_value, "to": compared_new}
        updates.append(f"{field} = :{field}")
        params[field] = (1 if new_value else 0) if field == "is_active" else new_value

    if not changes:
        return {
            "category": _serialize(row),
            "changed_fields": [],
            "changed": False,
            "action": ACTION_NEWS_CATEGORY_UPDATE,
        }

    slug = params.get("slug")
    if slug and _slug_taken(db, str(slug), exclude_id=int(category_id)):
        raise AdminActionError(409, f"Slug '{slug}' đã được dùng cho danh mục khác.")

    with audited_transaction(db):
        try:
            db.execute(
                text(
                    f"UPDATE news_categories SET {', '.join(updates)} "
                    "WHERE id = :category_id"
                ),
                params,
            )
        except IntegrityError:
            db.rollback()
            raise AdminActionError(409, f"Slug '{slug}' đã được dùng cho danh mục khác.")
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_NEWS_CATEGORY_UPDATE,
            target_username=f"category:{row['slug']}"[:50],
            metadata={
                "category_id": int(category_id),
                "name": row["name"],
                "changes": changes,
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()

    return {
        "category": _serialize(_fetch_category(db, category_id)),
        "changed_fields": sorted(changes),
        "changed": True,
        "action": ACTION_NEWS_CATEGORY_UPDATE,
    }


__all__ = [
    "FIELD_MAX_LENGTHS",
    "UPDATABLE_FIELDS",
    "create_admin_news_category",
    "list_admin_news_categories",
    "slugify",
    "update_admin_news_category",
]
