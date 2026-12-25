"""Quản lý tin tức cho trang quản trị (ADMIN04 / TASK 01).

Nguyên tắc:

- **Dữ liệu thật** từ bảng ``news`` (kèm ``news_categories``, ``news_attachments``,
  ``news_push_logs``) — tìm kiếm/lọc/phân trang ở backend (SQL).
- **Chỉ sửa thông tin được phép**: tiêu đề, tóm tắt, nội dung, danh mục, mã cổ
  phiếu, tên nguồn, thời điểm đăng, ảnh thu nhỏ, loại nội dung.
  **Không** sửa ``source``/``source_url``/``source_url_hash`` (khoá chống trùng
  của bộ thu thập), ``id``, ``created_at``.
- **Không xóa cứng**: không có endpoint DELETE (FastAPI trả 405).
- **Không tự động gửi lại Notify khi chỉnh sửa tin** — module này **không**
  import và không gọi bất kỳ hàm gửi thông báo nào; việc gửi chỉ do bộ thu thập
  (``app.scripts.check_news_notifications``) thực hiện cho tin **mới**.
- **Không có cột trạng thái hiển thị** trong schema ``news`` ⇒
  ``visibility_supported = False`` và không thêm/sửa schema (TASK 06).
- Phát hiện tin trùng: theo ``source_url`` và theo cặp (``title``, ngày đăng).
- **Audit bắt buộc cùng transaction** (ADMIN03/TASK 00): sửa tin + ghi
  ``admin_audit_logs`` commit cùng nhau; audit lỗi ⇒ rollback + 503.
- Tương thích MariaDB 10.1.48 (không CTE/window function/kiểu JSON).
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.cache import build_cache_key, get_cache
from app.core.config import get_settings
from app.services.admin_audit import ACTION_NEWS_UPDATE, record_admin_audit
from app.services.admin_common import (
    AdminActionError,
    audited_transaction,
    escape_like,
    total_pages,
)
from app.services.admin_dashboard import iso_datetime, utcnow_naive
from app.services.admin_users import DEFAULT_PAGE_SIZE

logger = logging.getLogger(__name__)

#: Cỡ trang tối đa cho danh sách tin (VPS 2GB — hạn chế payload).
MAX_NEWS_PAGE_SIZE = 100
#: Cỡ trang tối đa cho danh sách nhóm trùng.
MAX_DUPLICATE_PAGE_SIZE = 50
#: Số bản ghi tối đa lấy kèm mỗi nhóm trùng (ví dụ minh hoạ).
DUPLICATE_SAMPLE_LIMIT = 20
#: TTL cache cho thống kê tin trùng (giây) — giảm quét toàn bảng khi admin bấm lại.
DEFAULT_DUPLICATES_CACHE_TTL_SECONDS = 60
#: Cột được phép sắp xếp (whitelist — không nhận tên cột từ client).
SORT_FIELDS = {
    "published_at": "published_at",
    "created_at": "created_at",
    "updated_at": "updated_at",
    "id": "id",
    "title": "title",
}
#: Trường được phép sửa qua API quản trị.
UPDATABLE_FIELDS = (
    "title",
    "summary",
    "content",
    "category_id",
    "stock_symbol",
    "source_name",
    "published_at",
    "thumbnail_url",
    "content_type",
)
#: Giới hạn độ dài theo cột trong DB (chặn dữ liệu vượt cột trước khi ghi).
FIELD_MAX_LENGTHS = {
    "title": 500,
    "summary": 20000,
    "content": 200000,
    "source_name": 255,
    "thumbnail_url": 1000,
    "content_type": 30,
}
#: Số mã cổ phiếu tối đa trong 1 tin (sync gộp các mã cùng URL bằng dấu phẩy).
MAX_SYMBOLS_PER_NEWS = 10
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,20}$")
#: Giá trị ``content_type`` cho phép.
_CONTENT_TYPE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,30}$")

#: Lý do bị coi là trùng (giá trị trong ``duplicate_flags``).
DUPLICATE_BY_URL = "source_url"
DUPLICATE_BY_TITLE = "title_published_date"


def _like(value: str) -> str:
    return f"%{escape_like(value.lower())}%"


def _clamp_page(page: int, page_size: int, max_size: int) -> tuple[int, int]:
    safe_page = max(1, int(page or 1))
    safe_size = max(1, min(int(max_size), int(page_size or DEFAULT_PAGE_SIZE)))
    return safe_page, safe_size


def _symbol_conditions(symbol: str, params: dict[str, Any], alias: str = "n") -> str:
    """Điều kiện khớp mã trong cột ``stock_symbol`` (chuỗi có thể nhiều mã).

    Sync ghi nhiều mã dưới dạng ``A,B,C`` ⇒ so khớp theo token. Không dùng
    ``FIND_IN_SET`` để giữ tương thích cả SQLite (test) và MariaDB 10.1.48.
    """
    sym = symbol.strip().upper()
    params["sym"] = sym
    params["sym_first"] = f"{sym},%"
    params["sym_mid"] = f"%,{sym},%"
    params["sym_last"] = f"%,{sym}"
    col = f"{alias}.stock_symbol"
    return (
        f"({col} = :sym OR {col} LIKE :sym_first "
        f"OR {col} LIKE :sym_mid OR {col} LIKE :sym_last)"
    )


def _build_filters(
    *,
    search: str | None,
    symbol: str | None,
    category_id: int,
    source: str | None,
    date_from: date | None,
    date_to: date | None,
    duplicates_only: bool,
    alias: str = "n",
) -> tuple[list[str], dict[str, Any]]:
    """Dựng WHERE + tham số cho truy vấn danh sách tin."""
    conditions: list[str] = []
    params: dict[str, Any] = {}

    term = (search or "").strip()
    if term:
        # Chỉ tìm trên tiêu đề / mã / tên nguồn (không quét cột content LONGTEXT).
        params["search"] = _like(term)
        conditions.append(
            f"(LOWER({alias}.title) LIKE :search "
            f"OR LOWER(COALESCE({alias}.stock_symbol, '')) LIKE :search "
            f"OR LOWER(COALESCE({alias}.source_name, '')) LIKE :search)"
        )

    if (symbol or "").strip():
        conditions.append(_symbol_conditions(str(symbol), params, alias=alias))

    if category_id and int(category_id) > 0:
        params["category_id"] = int(category_id)
        conditions.append(f"{alias}.category_id = :category_id")

    if (source or "").strip() and str(source).strip().lower() != "all":
        params["source"] = str(source).strip()
        conditions.append(f"{alias}.source = :source")

    if date_from is not None:
        params["date_from"] = datetime.combine(date_from, time.min)
        conditions.append(f"{alias}.published_at >= :date_from")

    if date_to is not None:
        params["date_to_exclusive"] = datetime.combine(
            date_to + timedelta(days=1), time.min
        )
        conditions.append(f"{alias}.published_at < :date_to_exclusive")

    if duplicates_only:
        # Tin bị trùng theo URL nguồn hoặc theo (tiêu đề, ngày đăng).
        conditions.append(
            f"(EXISTS (SELECT 1 FROM news d1 WHERE d1.id <> {alias}.id "
            f"AND {alias}.source_url IS NOT NULL AND {alias}.source_url <> '' "
            f"AND d1.source_url = {alias}.source_url) "
            f"OR EXISTS (SELECT 1 FROM news d2 WHERE d2.id <> {alias}.id "
            f"AND {alias}.published_at IS NOT NULL "
            f"AND d2.title = {alias}.title "
            f"AND DATE(d2.published_at) = DATE({alias}.published_at)))"
        )
    return conditions, params


def _serialize_news_row(row: Any, *, categories: dict[int, str]) -> dict[str, Any]:
    """Chuyển 1 dòng ``news`` (mapping) → dict API (không gồm ``content``)."""
    category_id = row["category_id"]
    has_content = row["has_content"] if "has_content" in row.keys() else None
    return {
        "id": int(row["id"]),
        "category_id": int(category_id) if category_id is not None else None,
        "category_name": (
            categories.get(int(category_id)) if category_id is not None else None
        ),
        "stock_symbol": row["stock_symbol"],
        "title": row["title"],
        "summary": row["summary"],
        "source": row["source"],
        "source_name": row["source_name"],
        "source_url": row["source_url"],
        "published_at": iso_datetime(row["published_at"]),
        "thumbnail_url": row["thumbnail_url"],
        "content_type": row["content_type"],
        "created_at": iso_datetime(row["created_at"]),
        "updated_at": iso_datetime(row["updated_at"]),
        "has_content": bool(has_content) if has_content is not None else False,
        "attachments_count": 0,
        "duplicate": False,
        "duplicate_flags": [],
    }


def _load_categories(db: Session) -> dict[int, str]:
    try:
        rows = db.execute(
            text("SELECT id, name FROM news_categories ORDER BY id ASC")
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được bảng news_categories")
        return {}
    return {int(row[0]): str(row[1]) for row in rows}


def _attachment_counts(db: Session, news_ids: list[int]) -> dict[int, int]:
    if not news_ids:
        return {}
    params = {f"n{index}": int(value) for index, value in enumerate(news_ids)}
    placeholders = ", ".join(f":n{index}" for index in range(len(news_ids)))
    try:
        rows = db.execute(
            text(
                "SELECT news_id, COUNT(*) FROM news_attachments "
                f"WHERE news_id IN ({placeholders}) GROUP BY news_id"
            ),
            params,
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được bảng news_attachments")
        return {}
    return {int(row[0]): int(row[1]) for row in rows}


def _duplicate_flags(db: Session, rows: list[Any]) -> dict[int, list[str]]:
    """Cờ trùng cho các dòng trong 1 trang (truy vấn gộp — không N+1)."""
    flags: dict[int, list[str]] = {int(row["id"]): [] for row in rows}
    if not rows:
        return flags

    urls = sorted({str(row["source_url"]) for row in rows if row["source_url"]})
    if urls:
        url_params = {f"u{index}": value for index, value in enumerate(urls)}
        placeholders = ", ".join(f":u{index}" for index in range(len(urls)))
        try:
            duplicated = db.execute(
                text(
                    "SELECT source_url FROM news "
                    f"WHERE source_url IN ({placeholders}) "
                    "GROUP BY source_url HAVING COUNT(*) > 1"
                ),
                url_params,
            ).all()
        except SQLAlchemyError:
            db.rollback()
            duplicated = []
        duplicated_urls = {str(row[0]) for row in duplicated}
        for row in rows:
            if row["source_url"] and str(row["source_url"]) in duplicated_urls:
                flags[int(row["id"])].append(DUPLICATE_BY_URL)

    titles = sorted(
        {
            str(row["title"])
            for row in rows
            if row["title"] and row["published_at"] is not None
        }
    )
    if titles:
        title_params: dict[str, Any] = {
            f"t{index}": value for index, value in enumerate(titles)
        }
        placeholders = ", ".join(f":t{index}" for index in range(len(titles)))
        published_values = [
            row["published_at"] for row in rows if row["published_at"] is not None
        ]
        bounds = ""
        if published_values:
            title_params["dup_min"] = min(published_values)
            title_params["dup_max"] = max(published_values)
            bounds = "AND published_at >= :dup_min AND published_at <= :dup_max "
        try:
            duplicated_groups = db.execute(
                text(
                    "SELECT title, DATE(published_at) AS published_date "
                    f"FROM news WHERE title IN ({placeholders}) {bounds}"
                    "GROUP BY title, DATE(published_at) HAVING COUNT(*) > 1"
                ),
                title_params,
            ).all()
        except SQLAlchemyError:
            db.rollback()
            duplicated_groups = []
        keys = {(str(row[0]), str(row[1])[:10]) for row in duplicated_groups}
        for row in rows:
            if row["title"] and row["published_at"] is not None:
                key = (str(row["title"]), str(row["published_at"])[:10])
                if key in keys:
                    flags[int(row["id"])].append(DUPLICATE_BY_TITLE)

    return flags


def list_admin_news(
    db: Session,
    *,
    search: str | None = None,
    symbol: str | None = None,
    category_id: int = 0,
    source: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    duplicates_only: bool = False,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    sort_by: Literal[
        "published_at", "created_at", "updated_at", "id", "title"
    ] = "published_at",
    sort_order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    """Danh sách tin tức từ DB: tìm kiếm, lọc, phân trang backend."""
    safe_page, safe_size = _clamp_page(page, page_size, MAX_NEWS_PAGE_SIZE)
    if date_from is not None and date_to is not None and date_from > date_to:
        raise AdminActionError(422, "Khoảng ngày không hợp lệ (từ ngày > đến ngày).")

    conditions, params = _build_filters(
        search=search,
        symbol=symbol,
        category_id=category_id,
        source=source,
        date_from=date_from,
        date_to=date_to,
        duplicates_only=duplicates_only,
    )
    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    total = int(
        db.execute(text(f"SELECT COUNT(*) FROM news n {where_sql}"), params).scalar()
        or 0
    )

    column = SORT_FIELDS.get(sort_by, "published_at")
    direction = "DESC" if sort_order == "desc" else "ASC"
    list_params = {
        **params,
        "limit": safe_size,
        "offset": (safe_page - 1) * safe_size,
    }
    rows = (
        db.execute(
            text(
                "SELECT n.id, n.category_id, n.stock_symbol, n.title, n.summary, "
                "n.source, n.source_name, n.source_url, n.published_at, "
                "n.thumbnail_url, n.content_type, n.created_at, n.updated_at, "
                "CASE WHEN n.content IS NULL OR n.content = '' THEN 0 ELSE 1 END "
                "AS has_content "
                f"FROM news n {where_sql} "
                f"ORDER BY n.{column} {direction}, n.id DESC "
                "LIMIT :limit OFFSET :offset"
            ),
            list_params,
        )
        .mappings()
        .all()
    )

    categories = _load_categories(db)
    items = [_serialize_news_row(row, categories=categories) for row in rows]
    ids = [item["id"] for item in items]
    attachments = _attachment_counts(db, ids)
    duplicates = _duplicate_flags(db, rows)
    for item in items:
        item["attachments_count"] = attachments.get(item["id"], 0)
        item["duplicate_flags"] = sorted(duplicates.get(item["id"], []))
        item["duplicate"] = bool(item["duplicate_flags"])

    return {
        "items": items,
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": total_pages(total, safe_size),
        "filters": {
            "search": (search or "").strip() or None,
            "symbol": (symbol or "").strip().upper() or None,
            "category_id": int(category_id) if category_id else 0,
            "source": (source or "").strip() or None,
            "date_from": date_from.isoformat() if date_from else None,
            "date_to": date_to.isoformat() if date_to else None,
            "duplicates_only": bool(duplicates_only),
            "sort_by": sort_by,
            "sort_order": sort_order,
        },
        "visibility_supported": False,
        "read_only": False,
    }


def get_admin_news_facets(db: Session) -> dict[str, Any]:
    """Giá trị bộ lọc thật từ DB: danh mục, nguồn, mã cổ phiếu (kèm số lượng)."""
    try:
        category_rows = db.execute(
            text(
                "SELECT c.id, c.name, c.is_active, COUNT(n.id) AS news_count "
                "FROM news_categories c LEFT JOIN news n ON n.category_id = c.id "
                "GROUP BY c.id, c.name, c.is_active ORDER BY c.name ASC"
            )
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được danh mục tin cho bộ lọc")
        category_rows = []

    try:
        source_rows = db.execute(
            text(
                "SELECT source, COUNT(*) AS c FROM news "
                "WHERE source IS NOT NULL AND source <> '' "
                "GROUP BY source ORDER BY c DESC, source ASC"
            )
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được nguồn tin cho bộ lọc")
        source_rows = []

    try:
        symbol_rows = db.execute(
            text(
                "SELECT stock_symbol, COUNT(*) AS c FROM news "
                "WHERE stock_symbol IS NOT NULL AND stock_symbol <> '' "
                "GROUP BY stock_symbol ORDER BY c DESC, stock_symbol ASC LIMIT :limit"
            ),
            {"limit": 50},
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được mã cổ phiếu cho bộ lọc")
        symbol_rows = []

    try:
        total = int(db.execute(text("SELECT COUNT(*) FROM news")).scalar() or 0)
    except SQLAlchemyError:
        db.rollback()
        total = 0

    return {
        "categories": [
            {
                "value": int(row[0]),
                "label": str(row[1]),
                "is_active": bool(row[2]),
                "count": int(row[3]),
            }
            for row in category_rows
        ],
        "sources": [
            {"value": str(row[0]), "count": int(row[1])} for row in source_rows
        ],
        "symbols": [
            {"value": str(row[0]), "count": int(row[1])} for row in symbol_rows
        ],
        "total": total,
    }


def _fetch_news_row(db: Session, news_id: int) -> Any:
    row = (
        db.execute(
            text("SELECT * FROM news WHERE id = :news_id LIMIT 1"),
            {"news_id": int(news_id)},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise AdminActionError(404, "Không tìm thấy tin tức.")
    return row


def _news_duplicate_peers(db: Session, row: Any) -> dict[str, list[dict[str, Any]]]:
    """Các tin khác bị coi là trùng với tin này (tối đa ``DUPLICATE_SAMPLE_LIMIT``)."""
    by_url: list[dict[str, Any]] = []
    by_title: list[dict[str, Any]] = []
    if row["source_url"]:
        try:
            by_url = [
                {
                    "id": int(peer["id"]),
                    "title": peer["title"],
                    "published_at": iso_datetime(peer["published_at"]),
                }
                for peer in db.execute(
                    text(
                        "SELECT id, title, published_at FROM news "
                        "WHERE source_url = :source_url AND id <> :news_id "
                        "ORDER BY id ASC LIMIT :limit"
                    ),
                    {
                        "source_url": row["source_url"],
                        "news_id": int(row["id"]),
                        "limit": DUPLICATE_SAMPLE_LIMIT,
                    },
                )
                .mappings()
                .all()
            ]
        except SQLAlchemyError:
            db.rollback()
            logger.warning("Không kiểm tra được tin trùng theo URL")
    if row["published_at"] is not None and row["title"]:
        try:
            by_title = [
                {
                    "id": int(peer["id"]),
                    "title": peer["title"],
                    "published_at": iso_datetime(peer["published_at"]),
                    "source": peer["source"],
                }
                for peer in db.execute(
                    text(
                        "SELECT id, title, published_at, source FROM news "
                        "WHERE title = :title AND id <> :news_id "
                        "AND DATE(published_at) = DATE(:published_at) "
                        "ORDER BY id ASC LIMIT :limit"
                    ),
                    {
                        "title": row["title"],
                        "news_id": int(row["id"]),
                        "published_at": row["published_at"],
                        "limit": DUPLICATE_SAMPLE_LIMIT,
                    },
                )
                .mappings()
                .all()
            ]
        except SQLAlchemyError:
            db.rollback()
            logger.warning("Không kiểm tra được tin trùng theo tiêu đề/ngày")
    return {"by_source_url": by_url, "by_title_published_date": by_title}


def _news_push_summary(db: Session, news_id: int) -> dict[str, Any]:
    """Tóm tắt lịch sử gửi thông báo của tin (không lộ user/token)."""
    try:
        row = db.execute(
            text(
                "SELECT COUNT(*) AS total, "
                "SUM(CASE WHEN status = 'sent' THEN 1 ELSE 0 END) AS sent, "
                "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed, "
                "SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending, "
                "SUM(CASE WHEN status = 'processing' THEN 1 ELSE 0 END) "
                "AS processing, "
                "MAX(pushed_at) AS last_pushed_at "
                "FROM news_push_logs WHERE news_id = :news_id"
            ),
            {"news_id": int(news_id)},
        ).mappings().first()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được news_push_logs của tin %s", news_id)
        return {"available": False}
    if row is None:
        return {"available": False}
    return {
        "available": True,
        "total": int(row["total"] or 0),
        "sent": int(row["sent"] or 0),
        "failed": int(row["failed"] or 0),
        "pending": int(row["pending"] or 0),
        "processing": int(row["processing"] or 0),
        "last_pushed_at": iso_datetime(row["last_pushed_at"]),
    }


def get_admin_news_detail(db: Session, news_id: int) -> dict[str, Any]:
    """Chi tiết tin tức: đầy đủ trường + tệp đính kèm + tin trùng + lịch sử gửi."""
    row = _fetch_news_row(db, news_id)
    categories = _load_categories(db)
    try:
        attachments = (
            db.execute(
                text(
                    "SELECT id, news_id, file_name, file_url, file_type, created_at "
                    "FROM news_attachments WHERE news_id = :news_id "
                    "ORDER BY id ASC"
                ),
                {"news_id": int(news_id)},
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        db.rollback()
        attachments = []

    content = row["content"] or ""
    payload = _serialize_news_row(
        {**dict(row), "has_content": bool(content)}, categories=categories
    )
    payload.update(
        {
            "content": content,
            "content_length": len(content),
            "cafef_news_type": (
                int(row["cafef_news_type"])
                if row.get("cafef_news_type") is not None
                else None
            ),
            "attachments": [
                {
                    "id": int(item["id"]),
                    "news_id": int(item["news_id"]),
                    "file_name": item["file_name"],
                    "file_url": item["file_url"],
                    "file_type": item["file_type"],
                    "created_at": iso_datetime(item["created_at"]),
                }
                for item in attachments
            ],
            "attachments_count": len(attachments),
            "duplicates": _news_duplicate_peers(db, row),
            "notify": _news_push_summary(db, int(news_id)),
            "visibility_supported": False,
            "editable_fields": list(UPDATABLE_FIELDS),
        }
    )
    return payload


# --------------------------------------------------------------- cập nhật tin


def _normalize_published_at(raw: Any) -> datetime | None:
    """Chuẩn hoá thời điểm đăng (date/datetime/ISO 8601) → datetime naive UTC."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is not None:
            return raw.astimezone(timezone.utc).replace(tzinfo=None)
        return raw
    if isinstance(raw, date):
        return datetime.combine(raw, time.min)
    value = str(raw).strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.combine(date.fromisoformat(value[:10]), time.min)
        except ValueError:
            raise AdminActionError(
                400,
                "Thời điểm đăng không hợp lệ (định dạng YYYY-MM-DD hoặc ISO 8601).",
            )
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _normalize_symbols(raw: Any) -> str | None:
    """Chuẩn hoá danh sách mã cổ phiếu (``A,B``) — chỉ chữ in hoa và số."""
    if raw is None:
        return None
    value = str(raw).strip().upper()
    if not value:
        return None
    cleaned: list[str] = []
    for token in (part.strip() for part in value.split(",")):
        if not token:
            continue
        if not _SYMBOL_RE.match(token):
            raise AdminActionError(
                400,
                "Mã cổ phiếu không hợp lệ (chỉ gồm chữ in hoa và số, tối đa 20 ký tự).",
            )
        if token not in cleaned:
            cleaned.append(token)
    if not cleaned:
        return None
    if len(cleaned) > MAX_SYMBOLS_PER_NEWS:
        raise AdminActionError(
            400, f"Một tin tối đa {MAX_SYMBOLS_PER_NEWS} mã cổ phiếu."
        )
    return ",".join(sorted(cleaned))


def _normalize_news_field(db: Session, field: str, raw: Any) -> Any:
    """Chuẩn hoá + kiểm tra 1 trường được phép sửa (lỗi ⇒ 400, không ghi DB)."""
    if field == "published_at":
        return _normalize_published_at(raw)

    if field == "category_id":
        if raw is None or raw == "":
            return None
        try:
            category_id = int(raw)
        except (TypeError, ValueError):
            raise AdminActionError(400, "Danh mục tin không hợp lệ.")
        exists = db.execute(
            text("SELECT id FROM news_categories WHERE id = :id LIMIT 1"),
            {"id": category_id},
        ).first()
        if not exists:
            raise AdminActionError(400, "Danh mục tin không tồn tại.")
        return category_id

    if field == "stock_symbol":
        return _normalize_symbols(raw)

    max_length = FIELD_MAX_LENGTHS[field]
    if raw is None:
        if field in {"title", "content"}:
            raise AdminActionError(
                400, "Tiêu đề và nội dung tin không được để trống."
            )
        return None
    value = str(raw).strip()
    if not value:
        if field in {"title", "content"}:
            raise AdminActionError(
                400, "Tiêu đề và nội dung tin không được để trống."
            )
        return None
    if len(value) > max_length:
        raise AdminActionError(400, f"Trường {field} tối đa {max_length} ký tự.")
    if field == "thumbnail_url":
        lowered = value.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            raise AdminActionError(
                400, "URL ảnh phải bắt đầu bằng http:// hoặc https://."
            )
    if field == "content_type" and not _CONTENT_TYPE_RE.match(value):
        raise AdminActionError(
            400,
            "Loại nội dung chỉ gồm chữ, số, dấu chấm, gạch dưới hoặc gạch ngang.",
        )
    return value


def _same_value(field: str, current: Any, new_value: Any) -> bool:
    """So sánh giá trị cũ/mới (bỏ microsecond với datetime, so chuỗi với text)."""
    if field == "published_at":
        current_dt = (
            current.replace(microsecond=0)
            if isinstance(current, datetime)
            else current
        )
        return current_dt == new_value
    if current is None and new_value is None:
        return True
    if current is None or new_value is None:
        return False
    return str(current) == str(new_value)


def update_admin_news(
    db: Session,
    *,
    admin: Any,
    news_id: int,
    fields: dict[str, Any],
    ip_address: str | None = None,
) -> dict[str, Any]:
    """Sửa thông tin được phép của tin tức.

    - **Không** gửi lại thông báo (``notification_triggered`` luôn ``False``).
    - **Không** xóa tin; **không** đổi ``source``/``source_url``/``source_url_hash``.
    - Audit bắt buộc cùng transaction (audit lỗi ⇒ rollback + 503).
    """
    row = _fetch_news_row(db, news_id)
    changes: dict[str, dict[str, Any]] = {}
    updates: list[str] = []
    params: dict[str, Any] = {"news_id": int(news_id)}

    for field, raw in (fields or {}).items():
        if field not in UPDATABLE_FIELDS:
            continue  # Bỏ qua trường ngoài allowlist (source, source_url, id…)
        new_value = _normalize_news_field(db, field, raw)
        current = row[field]
        if _same_value(field, current, new_value):
            continue
        if field == "published_at":
            changes[field] = {
                "from": iso_datetime(current),
                "to": iso_datetime(new_value),
            }
        else:
            changes[field] = {"from": current, "to": new_value}
        updates.append(f"{field} = :{field}")
        params[field] = new_value

    if not changes:
        return {
            "news": get_admin_news_detail(db, news_id),
            "changed_fields": [],
            "changed": False,
            "notification_triggered": False,
        }

    params["updated_at"] = utcnow_naive()
    updates.append("updated_at = :updated_at")

    with audited_transaction(db):
        db.execute(
            text(f"UPDATE news SET {', '.join(updates)} WHERE id = :news_id"),
            params,
        )
        record_admin_audit(
            db,
            admin=admin,
            action=ACTION_NEWS_UPDATE,
            target_username=(str(row["stock_symbol"] or "")[:50] or None),
            metadata={
                "news_id": int(news_id),
                "title": row["title"],
                "changes": changes,
            },
            ip_address=ip_address,
            commit=False,
        )
        db.commit()

    return {
        "news": get_admin_news_detail(db, news_id),
        "changed_fields": sorted(changes),
        "changed": True,
        # Không bao giờ gửi lại thông báo khi chỉnh sửa tin (kể cả tin cũ).
        "notification_triggered": False,
    }


# ---------------------------------------------------------- phát hiện tin trùng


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


def _duplicates_cache_ttl() -> int:
    try:
        value = getattr(
            get_settings(),
            "ADMIN_CONTENT_CACHE_TTL_SECONDS",
            DEFAULT_DUPLICATES_CACHE_TTL_SECONDS,
        )
        return max(0, int(value))
    except Exception:  # noqa: BLE001
        return DEFAULT_DUPLICATES_CACHE_TTL_SECONDS


def _duplicate_groups_url(
    db: Session, *, limit: int, offset: int
) -> tuple[int, list[dict[str, Any]]]:
    total = int(
        db.execute(
            text(
                "SELECT COUNT(*) FROM ("
                "SELECT source_url FROM news "
                "WHERE source_url IS NOT NULL AND source_url <> '' "
                "GROUP BY source_url HAVING COUNT(*) > 1) dup_groups"
            )
        ).scalar()
        or 0
    )
    rows = db.execute(
        text(
            "SELECT source_url, COUNT(*) AS c, MIN(published_at) AS first_published "
            "FROM news WHERE source_url IS NOT NULL AND source_url <> '' "
            "GROUP BY source_url HAVING COUNT(*) > 1 "
            "ORDER BY c DESC, source_url ASC LIMIT :limit OFFSET :offset"
        ),
        {"limit": limit, "offset": offset},
    ).all()
    groups: list[dict[str, Any]] = []
    for row in rows:
        source_url = str(row[0])
        samples = (
            db.execute(
                text(
                    "SELECT id, title, published_at FROM news "
                    "WHERE source_url = :source_url ORDER BY id ASC LIMIT :limit"
                ),
                {"source_url": source_url, "limit": DUPLICATE_SAMPLE_LIMIT},
            )
            .mappings()
            .all()
        )
        groups.append(
            {
                "kind": DUPLICATE_BY_URL,
                "key": source_url,
                "count": int(row[1]),
                "first_published_at": iso_datetime(row[2]),
                "samples": [
                    {
                        "id": int(sample["id"]),
                        "title": sample["title"],
                        "published_at": iso_datetime(sample["published_at"]),
                    }
                    for sample in samples
                ],
            }
        )
    return total, groups


def _duplicate_groups_title(
    db: Session, *, limit: int, offset: int
) -> tuple[int, list[dict[str, Any]]]:
    total = int(
        db.execute(
            text(
                "SELECT COUNT(*) FROM ("
                "SELECT title, DATE(published_at) AS published_date FROM news "
                "WHERE published_at IS NOT NULL "
                "AND title IS NOT NULL AND title <> '' "
                "GROUP BY title, DATE(published_at) "
                "HAVING COUNT(*) > 1) dup_groups"
            )
        ).scalar()
        or 0
    )
    rows = db.execute(
        text(
            "SELECT title, DATE(published_at) AS published_date, COUNT(*) AS c "
            "FROM news WHERE published_at IS NOT NULL "
            "AND title IS NOT NULL AND title <> '' "
            "GROUP BY title, DATE(published_at) HAVING COUNT(*) > 1 "
            "ORDER BY c DESC, title ASC LIMIT :limit OFFSET :offset"
        ),
        {"limit": limit, "offset": offset},
    ).all()
    groups: list[dict[str, Any]] = []
    for row in rows:
        title = str(row[0])
        published_date = str(row[1])[:10]
        samples = (
            db.execute(
                text(
                    "SELECT id, title, published_at, source FROM news "
                    "WHERE title = :title AND DATE(published_at) = :published_date "
                    "ORDER BY id ASC LIMIT :limit"
                ),
                {
                    "title": title,
                    "published_date": published_date,
                    "limit": DUPLICATE_SAMPLE_LIMIT,
                },
            )
            .mappings()
            .all()
        )
        groups.append(
            {
                "kind": DUPLICATE_BY_TITLE,
                "key": f"{title} · {published_date}",
                "title": title,
                "published_date": published_date,
                "count": int(row[2]),
                "samples": [
                    {
                        "id": int(sample["id"]),
                        "title": sample["title"],
                        "published_at": iso_datetime(sample["published_at"]),
                        "source": sample["source"],
                    }
                    for sample in samples
                ],
            }
        )
    return total, groups


def _list_duplicates(
    db: Session,
    *,
    kind: str,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    safe_page, safe_size = _clamp_page(page, page_size, MAX_DUPLICATE_PAGE_SIZE)
    offset = (safe_page - 1) * safe_size

    if kind == "source_url":
        url_total, groups = _duplicate_groups_url(db, limit=safe_size, offset=offset)
        title_total = 0
        total = url_total
    elif kind == DUPLICATE_BY_TITLE:
        url_total = 0
        title_total, groups = _duplicate_groups_title(
            db, limit=safe_size, offset=offset
        )
        total = title_total
    else:
        url_total, url_groups = _duplicate_groups_url(db, limit=safe_size, offset=0)
        title_total, title_groups = _duplicate_groups_title(
            db, limit=safe_size, offset=0
        )
        groups = sorted(
            [*url_groups, *title_groups],
            key=lambda item: (-int(item["count"]), item["kind"], item["key"]),
        )
        total = url_total + title_total
        if len(groups) > safe_size:
            groups = groups[offset : offset + safe_size]

    try:
        news_total = int(db.execute(text("SELECT COUNT(*) FROM news")).scalar() or 0)
    except SQLAlchemyError:
        db.rollback()
        news_total = 0

    return {
        "groups": groups,
        "total_groups": total,
        "url_groups": url_total,
        "title_groups": title_total,
        "page": safe_page,
        "page_size": safe_size,
        "total_pages": total_pages(total, safe_size),
        "kind": kind,
        "scanned_news": news_total,
        "read_only": True,
    }


def list_admin_news_duplicates(
    db: Session,
    *,
    kind: Literal["all", "source_url", "title_published_date"] = "all",
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """Phát hiện tin trùng: theo URL nguồn và theo (tiêu đề, ngày đăng).

    Kết quả được cache in-process TTL ngắn (``ADMIN_CONTENT_CACHE_TTL_SECONDS``)
    vì phép gộp nhóm quét toàn bảng ``news``.
    """
    ttl = _duplicates_cache_ttl()
    key_suffix = f"news-duplicates:{kind}:{page}:{page_size}"

    def _compute() -> dict[str, Any]:
        return _list_duplicates(db, kind=kind, page=page, page_size=page_size)

    result = _cached(key_suffix, _compute, ttl)
    if isinstance(result, dict):
        return {**result, "cache_enabled": ttl > 0, "cache_ttl_seconds": ttl}
    return _compute()


__all__ = [
    "DUPLICATE_BY_TITLE",
    "DUPLICATE_BY_URL",
    "DEFAULT_DUPLICATES_CACHE_TTL_SECONDS",
    "FIELD_MAX_LENGTHS",
    "MAX_DUPLICATE_PAGE_SIZE",
    "MAX_NEWS_PAGE_SIZE",
    "MAX_SYMBOLS_PER_NEWS",
    "SORT_FIELDS",
    "UPDATABLE_FIELDS",
    "get_admin_news_detail",
    "get_admin_news_facets",
    "list_admin_news",
    "list_admin_news_duplicates",
    "update_admin_news",
]
