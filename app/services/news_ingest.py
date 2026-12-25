"""Lưu trữ tin tức đã thu thập (ADMIN04 / TASK 05 — tách bạch 3 lớp).

Kiến trúc 3 lớp cho luồng tin tức (chi tiết: ``STOCKMATE_ADMIN_PHASE_04_REVIEW/``):

1. **Thu thập (collector)** — lấy tin từ nguồn công khai (hiện tại:
   ``app.scripts.sync_news.fetch_stock_news`` / ``fetch_news_detail``; ADMIN05 sẽ
   chuyển sang ``StockMateCollector`` trên VPS riêng, gửi dữ liệu qua HTTPS).
2. **Lưu trữ (ingest/core)** — **module này**: chỉ nhận dữ liệu đã chuẩn hoá và
   ghi ``news``/``news_attachments``; **không** gọi mạng, **không** gửi thông báo,
   **không** chứa credential.
3. **Thông báo (notify)** — ``app.scripts.check_news_notifications`` (push Expo)
   chỉ chạy **tại API chính**, sau khi dữ liệu đã commit và **chỉ cho tin mới**.

Nhờ ranh giới này, khi tách collector sang VPS riêng (ADMIN05) chỉ cần thay lớp 1:
API chính vẫn dùng lớp 2 + lớp 3, không cần đưa database credential hay push secret
sang collector.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from sqlalchemy import text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

#: Cột ghi vào bảng ``news`` khi lưu 1 tin (khớp ``sync_news`` hiện tại).
NEWS_INSERT_COLUMNS = (
    "category_id",
    "stock_symbol",
    "title",
    "summary",
    "content",
    "source",
    "source_url",
    "source_name",
    "published_at",
    "thumbnail_url",
    "content_type",
)

#: Tham số chống tracking khi chuẩn hoá URL nguồn.
_TRACKING_PREFIXES = ("utm_",)

#: ADMIN05A: ánh xạ ``NewsType`` CafeF → slug danh mục (dùng chung cho
#: ``sync_news`` và API collector — collector gửi ``cafef_news_type``).
CAFEF_NEWS_TYPE_SLUGS: dict[int, str] = {
    0: "tat-ca",
    1: "sxkd-phan-tich",
    2: "tra-co-tuc",
    3: "thay-doi-nhan-su",
    4: "tang-von-co-phieu-quy",
    5: "gd-co-dong-lon-co-dong-noi-bo",
}

#: Độ dài tối đa cột ``news.stock_symbol`` (schema production: VARCHAR(20)).
NEWS_SYMBOL_MAX_LENGTH = 20

#: Trạng thái hàng đợi thông báo tin tức bền vững (``news_notify_queue``).
QUEUE_STATUS_PENDING = "pending"
QUEUE_STATUS_PROCESSING = "processing"
QUEUE_STATUS_DONE = "done"
QUEUE_STATUS_FAILED = "failed"
QUEUE_STATUS_SKIPPED = "skipped"

_NOT_QUEUED_STATUSES = {QUEUE_STATUS_DONE, QUEUE_STATUS_SKIPPED}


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
            parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def is_recent_news(
    published_at: Any, max_age_hours: int, *, now: datetime | None = None
) -> bool:
    """Tin có đủ mới để được phép phát thông báo không (chặn dữ liệu lịch sử)."""
    parsed = _parse_dt(published_at)
    if parsed is None:
        return False
    reference = (now or utcnow_naive()).replace(tzinfo=None)
    return parsed >= reference - timedelta(hours=max(1, int(max_age_hours)))


# --------------------------------------------------------------------- thuần
def normalize_url(url: str, base_url: str = "https://cafef.vn") -> str:
    """Chuẩn hoá URL nguồn (bỏ tham số tracking ``utm_*``, bỏ fragment)."""
    absolute = urljoin(base_url, str(url).strip())
    parts = urlsplit(absolute)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith(_TRACKING_PREFIXES)
    ]
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), "")
    )


def make_url_hash(url: str) -> str:
    """Khoá chống trùng URL nguồn (SHA-256)."""
    return hashlib.sha256(str(url).encode("utf-8")).hexdigest()


def merge_symbol_lists(existing: str | None, new_symbol: str | None) -> str | None:
    """Gộp danh sách mã (``A,B``) không trùng, sắp xếp tăng dần."""
    symbols = {
        token.strip()
        for value in (existing, new_symbol)
        if value
        for token in str(value).split(",")
        if token.strip()
    }
    if not symbols:
        return None
    return ",".join(sorted(symbols))


def dedupe_collected_items(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Gộp các tin cùng URL nguồn (lấy từ nhiều mã) thành 1 tin duy nhất.

    - ``stock_symbol`` gộp thành danh sách mã.
    - Ưu tiên ``summary`` khác rỗng đầu tiên gặp được.
    - Không thay đổi các trường khác của tin đầu tiên.
    """
    deduplicated: dict[str, dict[str, Any]] = {}
    for item in items:
        key = str(item.get("source_url_hash") or make_url_hash(item.get("source_url")))
        existing = deduplicated.get(key)
        if existing is None:
            deduplicated[key] = dict(item)
            continue
        existing["stock_symbol"] = merge_symbol_lists(
            existing.get("stock_symbol"), item.get("stock_symbol")
        )
        if not existing.get("summary") and item.get("summary"):
            existing["summary"] = item["summary"]
    return list(deduplicated.values())


def fit_symbol_list(value: str | None, max_length: int = NEWS_SYMBOL_MAX_LENGTH) -> str | None:
    """Giới hạn danh sách mã cho vừa cột ``news.stock_symbol`` (VARCHAR(20)).

    Giữ nguyên thứ tự đã sắp xếp của ``merge_symbol_lists``; bỏ bớt mã cuối nếu
    vượt độ dài cho phép (không cắt giữa mã).
    """
    if not value:
        return None
    symbols = [token.strip() for token in str(value).split(",") if token.strip()]
    if not symbols:
        return None
    kept: list[str] = []
    for symbol in symbols:
        candidate = ",".join(kept + [symbol])
        if len(candidate) > max_length:
            break
        kept.append(symbol)
    if not kept:
        # Mã đơn lẻ dài hơn giới hạn (không xảy ra với mã chứng khoán 3 ký tự)
        return symbols[0][:max_length] or None
    return ",".join(kept)


def table_exists(db: Session, name: str) -> bool:
    """Bảng có tồn tại trong database hiện tại không (SQLite + MariaDB)."""
    try:
        if _is_sqlite(db):
            row = db.execute(
                text(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = :name"
                ),
                {"name": name},
            ).first()
            return row is not None
        row = db.execute(text("SHOW TABLES LIKE :name"), {"name": name}).first()
        return row is not None
    except SQLAlchemyError:
        return False


# ------------------------------------------------------------------ DB: đọc
def resolve_category_map(db: Session) -> dict[str, int]:
    """Bản đồ ``slug → id`` của các danh mục tin đang bật."""
    rows = (
        db.execute(
            text("SELECT id, slug FROM news_categories WHERE is_active = 1")
        )
        .mappings()
        .all()
    )
    return {str(row["slug"]): int(row["id"]) for row in rows if row["slug"]}


def missing_categories(
    category_map: dict[str, int], required_slugs: Iterable[str]
) -> list[str]:
    """Các slug bắt buộc chưa có trong ``news_categories`` (đang bật)."""
    return [slug for slug in required_slugs if slug not in category_map]


def load_news_index(
    db: Session, *, source: str = "CafeF", has_attachments: bool = True
) -> dict[str, dict[str, Any]]:
    """Chỉ số tin đã có theo URL đã chuẩn hoá (để biết tin mới & tránh tải lại)."""
    rows = (
        db.execute(
            text(
                "SELECT n.id, n.source_url, n.content, "
                "CASE WHEN :has_attachments = 1 THEN ("
                "  SELECT COUNT(*) FROM news_attachments na WHERE na.news_id = n.id"
                ") ELSE 0 END AS attachment_count "
                "FROM news n WHERE n.source = :source"
            ),
            {"has_attachments": 1 if has_attachments else 0, "source": source},
        )
        .mappings()
        .all()
    )
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not row["source_url"]:
            continue
        index[normalize_url(row["source_url"])] = {
            "id": int(row["id"]),
            "source_url": row["source_url"],
            "content": row["content"],
            "attachment_count": int(row["attachment_count"] or 0),
        }
    return index


# --------------------------------------------------------------- DB: ghi
#: Upsert tin theo khoá chống trùng ``source_url_hash`` (UNIQUE).
#: ADMIN04 / TASK 05: bổ sung ``source_url_hash`` vào INSERT (khi bảng có cột —
#: ``has_hash``) để ``ON DUPLICATE KEY UPDATE`` + tìm lại id theo hash hoạt động
#: đúng như thiết kế ban đầu (trước đây hash bị bỏ khỏi INSERT nên không kích
#: hoạt được khoá UNIQUE và id không tìm thấy).
_UPSERT_NEWS_SQL = text(
    """
    INSERT INTO news (
        category_id,
        stock_symbol,
        title,
        summary,
        content,
        source,
        source_url,
        source_url_hash,
        source_name,
        published_at,
        thumbnail_url,
        content_type
    )
    VALUES (
        :category_id,
        :stock_symbol,
        :title,
        :summary,
        :content,
        :source,
        :source_url,
        :source_url_hash,
        :source_name,
        :published_at,
        :thumbnail_url,
        :content_type
    )
    ON DUPLICATE KEY UPDATE
        stock_symbol = VALUES(stock_symbol),
        title = VALUES(title),
        summary = COALESCE(VALUES(summary), summary),
        content = COALESCE(VALUES(content), content),
        source_name = COALESCE(VALUES(source_name), source_name),
        published_at = COALESCE(VALUES(published_at), published_at),
        thumbnail_url = COALESCE(VALUES(thumbnail_url), thumbnail_url),
        category_id = COALESCE(VALUES(category_id), category_id)
    """
)

#: Upsert dùng khi bảng ``news`` chưa có cột ``source_url_hash`` (không có khoá
#: chống trùng theo hash ⇒ chỉ ghi mới/không xác định được dòng cũ).
_UPSERT_NEWS_SQL_NO_HASH = text(
    """
    INSERT INTO news (
        category_id,
        stock_symbol,
        title,
        summary,
        content,
        source,
        source_url,
        source_name,
        published_at,
        thumbnail_url,
        content_type
    )
    VALUES (
        :category_id,
        :stock_symbol,
        :title,
        :summary,
        :content,
        :source,
        :source_url,
        :source_name,
        :published_at,
        :thumbnail_url,
        :content_type
    )
    """
)

_ATTACHMENT_INSERT_SQL = text(
    """
    INSERT INTO news_attachments (news_id, file_name, file_url, file_type)
    VALUES (:news_id, :file_name, :file_url, :file_type)
    """
)


def _is_sqlite(db: Session) -> bool:
    try:
        return db.get_bind().dialect.name == "sqlite"
    except Exception:  # noqa: BLE001
        return False


def _find_saved_id(db: Session, item: dict[str, Any], has_hash: bool) -> int | None:
    if has_hash and item.get("source_url_hash"):
        row = db.execute(
            text("SELECT id FROM news WHERE source_url_hash = :url_hash LIMIT 1"),
            {"url_hash": item["source_url_hash"]},
        ).first()
    else:
        row = db.execute(
            text("SELECT id FROM news WHERE source_url = :source_url LIMIT 1"),
            {"source_url": item.get("source_url")},
        ).first()
    return int(row[0]) if row else None


def _save_sqlite(db: Session, params: dict[str, Any], *, has_hash: bool) -> int:
    """Nhánh SQLite (chỉ dùng cho test offline) — tương đương ``ON DUPLICATE KEY``."""
    existing_id = None
    if has_hash and params.get("source_url_hash"):
        existing_id = db.execute(
            text("SELECT id FROM news WHERE source_url_hash = :url_hash LIMIT 1"),
            {"url_hash": params["source_url_hash"]},
        ).scalar()
    if existing_id is None:
        existing_id = db.execute(
            text("SELECT id FROM news WHERE source_url = :source_url LIMIT 1"),
            {"source_url": params.get("source_url")},
        ).scalar()
    if existing_id is None:
        columns = list(NEWS_INSERT_COLUMNS)
        if has_hash and params.get("source_url_hash"):
            columns.append("source_url_hash")
        placeholders = ", ".join(f":{name}" for name in columns)
        result = db.execute(
            text(f"INSERT INTO news ({', '.join(columns)}) VALUES ({placeholders})"),
            params,
        )
        return int(result.lastrowid)
    db.execute(
        text(
            "UPDATE news SET stock_symbol = :stock_symbol, title = :title, "
            "summary = COALESCE(:summary, summary), "
            "content = COALESCE(:content, content), "
            "source_name = COALESCE(:source_name, source_name), "
            "published_at = COALESCE(:published_at, published_at), "
            "thumbnail_url = COALESCE(:thumbnail_url, thumbnail_url), "
            "category_id = COALESCE(:category_id, category_id) "
            "WHERE id = :news_id"
        ),
        {**params, "news_id": int(existing_id)},
    )
    return int(existing_id)


def save_news_item(
    db: Session,
    *,
    item: dict[str, Any],
    category_id: int,
    content: str | None = None,
    source_name: str | None = None,
    attachments: Iterable[dict[str, Any]] | None = None,
    has_hash: bool = True,
    has_attachments: bool = True,
    detail_fetched: bool = False,
) -> int | None:
    """Ghi 1 tin (upsert) + thay tệp đính kèm nếu vừa tải chi tiết.

    Không commit (caller quản lý transaction/commit định kỳ như ``sync_news``).
    Trả về ``news.id`` sau khi lưu (hoặc ``None`` nếu không xác định được).
    """
    params: dict[str, Any] = {
        "category_id": category_id,
        "stock_symbol": item.get("stock_symbol"),
        "title": item.get("title"),
        "summary": item.get("summary"),
        "content": content,
        "source": item.get("source"),
        "source_url": item.get("source_url"),
        "source_name": source_name,
        "published_at": item.get("published_at"),
        "thumbnail_url": item.get("thumbnail_url"),
        "content_type": item.get("content_type"),
    }
    if has_hash:
        params["source_url_hash"] = item.get("source_url_hash")

    if _is_sqlite(db):
        news_id = _save_sqlite(db, params, has_hash=has_hash)
    else:
        hashed = bool(has_hash and params.get("source_url_hash"))
        db.execute(_UPSERT_NEWS_SQL if hashed else _UPSERT_NEWS_SQL_NO_HASH, params)
        db.flush()
        news_id = _find_saved_id(db, item, hashed)

    if news_id is None:
        return None

    attachment_list = list(attachments or [])
    if has_attachments and detail_fetched and attachment_list:
        # Chỉ bổ sung khi thực sự tìm thấy file mới; không xóa file cũ nếu rỗng.
        db.execute(
            text("DELETE FROM news_attachments WHERE news_id = :news_id"),
            {"news_id": news_id},
        )
        db.execute(
            _ATTACHMENT_INSERT_SQL,
            [{"news_id": news_id, **attachment} for attachment in attachment_list],
        )
        logger.info(
            "Đã cập nhật tệp đính kèm | news_id=%s | files=%s",
            news_id,
            len(attachment_list),
        )
    return news_id


# --------------------------------------------- ADMIN05A: ingest + queue bền vững
_UPDATE_NEWS_BY_ID_SQL = (
    "UPDATE news SET "
    "category_id = :category_id, "
    "stock_symbol = :stock_symbol, "
    "title = :title, "
    "summary = COALESCE(:summary, summary), "
    "content = COALESCE(:content, content), "
    "source = :source, "
    "source_url = :source_url, "
    "source_name = COALESCE(:source_name, source_name), "
    "published_at = COALESCE(:published_at, published_at), "
    "thumbnail_url = COALESCE(:thumbnail_url, thumbnail_url), "
    "content_type = :content_type"
)

_UPDATE_NEWS_BY_ID_HASH_SQL = (
    _UPDATE_NEWS_BY_ID_SQL
    + ", source_url_hash = :source_url_hash "
    "WHERE id = :news_id"
)
_UPDATE_NEWS_BY_ID_NO_HASH_SQL = _UPDATE_NEWS_BY_ID_SQL + " WHERE id = :news_id"


def _find_existing_for_ingest(
    db: Session, source_url: str, url_hash: str | None
) -> dict[str, Any] | None:
    """Tìm tin đã có theo ``source_url_hash`` rồi fallback theo ``source_url``."""
    if url_hash:
        row = (
            db.execute(
                text(
                    "SELECT id, stock_symbol, source_url_hash FROM news "
                    "WHERE source_url_hash = :url_hash LIMIT 1"
                ),
                {"url_hash": url_hash},
            )
            .mappings()
            .first()
        )
        if row:
            return dict(row)
    row = (
        db.execute(
            text(
                "SELECT id, stock_symbol, source_url_hash FROM news "
                "WHERE source_url = :source_url ORDER BY id ASC LIMIT 1"
            ),
            {"source_url": source_url},
        )
        .mappings()
        .first()
    )
    return dict(row) if row else None


def enqueue_news_notify(
    db: Session, news_id: int, *, now: datetime | None = None
) -> bool:
    """Thêm ``news_id`` vào hàng đợi thông báo bền vững (idempotent theo UNIQUE).

    Phải gọi trong **cùng transaction** với việc tạo tin mới. Trả ``True`` nếu
    dòng hàng đợi được tạo mới (chưa từng có).
    """
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    if _is_sqlite(db):
        sql = (
            "INSERT OR IGNORE INTO news_notify_queue "
            "(news_id, status, attempts, created_at) "
            "VALUES (:news_id, :status, 0, :now)"
        )
    else:
        sql = (
            "INSERT IGNORE INTO news_notify_queue "
            "(news_id, status, attempts, created_at) "
            "VALUES (:news_id, :status, 0, :now)"
        )
    result = db.execute(
        text(sql),
        {"news_id": int(news_id), "status": QUEUE_STATUS_PENDING, "now": stamp},
    )
    return int(result.rowcount or 0) == 1


def _save_attachments(
    db: Session,
    news_id: int,
    attachments: Iterable[dict[str, Any]],
    *,
    detail_fetched: bool,
    has_attachments: bool,
) -> None:
    attachment_list = list(attachments or [])
    if not (has_attachments and detail_fetched and attachment_list):
        return
    # Chỉ bổ sung khi thực sự tìm thấy file mới; không xóa file cũ nếu rỗng.
    db.execute(
        text("DELETE FROM news_attachments WHERE news_id = :news_id"),
        {"news_id": news_id},
    )
    db.execute(
        _ATTACHMENT_INSERT_SQL,
        [{"news_id": news_id, **attachment} for attachment in attachment_list],
    )


def ingest_news_item(
    db: Session,
    *,
    item: dict[str, Any],
    category_id: int,
    content: str | None = None,
    source_name: str | None = None,
    attachments: Iterable[dict[str, Any]] | None = None,
    has_hash: bool = True,
    has_attachments: bool = True,
    detail_fetched: bool = False,
    has_notify_queue: bool = False,
    enqueue_notify: bool = True,
    max_notify_age_hours: int = 48,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Ghi 1 tin (upsert) + xếp hàng thông báo **trong cùng transaction**.

    Khác ``save_news_item`` (ADMIN04, giữ nguyên để tương thích):

    - Trả về cờ ``created`` xác định tin **mới** thật sự (dựa trên
      ``source_url_hash`` UNIQUE + rowcount INSERT); tin đã có được cập nhật,
      **không** xếp hàng thông báo.
    - Gộp danh sách mã với bản ghi cũ (không ghi đè mất mã của mã khác).
    - Tin mới & đủ mới (``max_notify_age_hours``) ⇒ chèn ``news_notify_queue``
      cùng transaction (rollback tin ⇒ rollback cả hàng đợi).
    - Không commit (caller quản lý savepoint/transaction).

    Trả ``{"news_id", "created", "notify_enqueued"}``.
    """
    stamp = (now or utcnow_naive()).replace(tzinfo=None)
    prepared = dict(item)
    source_url = normalize_url(prepared.get("source_url") or "")
    if source_url:
        prepared["source_url"] = source_url
    url_hash = prepared.get("source_url_hash") or (
        make_url_hash(source_url) if source_url else None
    )
    prepared["source_url_hash"] = url_hash

    existing = _find_existing_for_ingest(
        db, prepared.get("source_url"), url_hash if has_hash else None
    )
    merged_symbols = fit_symbol_list(
        merge_symbol_lists(
            existing.get("stock_symbol") if existing else None,
            prepared.get("stock_symbol"),
        )
    )
    params: dict[str, Any] = {
        "category_id": category_id,
        "stock_symbol": merged_symbols,
        "title": prepared.get("title"),
        "summary": prepared.get("summary"),
        "content": content,
        "source": prepared.get("source"),
        "source_url": prepared.get("source_url"),
        "source_name": source_name,
        "published_at": prepared.get("published_at"),
        "thumbnail_url": prepared.get("thumbnail_url"),
        "content_type": prepared.get("content_type"),
    }
    if has_hash:
        params["source_url_hash"] = url_hash

    created = False
    news_id: int | None = None

    if existing is not None:
        news_id = int(existing["id"])
        params["news_id"] = news_id
        update_sql = (
            _UPDATE_NEWS_BY_ID_HASH_SQL if has_hash else _UPDATE_NEWS_BY_ID_NO_HASH_SQL
        )
        db.execute(text(update_sql), params)
        if has_hash and not existing.get("source_url_hash") and url_hash:
            # Bổ sung hash cho bản ghi cũ (tạo từ trước khi có cột hash).
            db.execute(
                text("UPDATE news SET source_url_hash = :url_hash WHERE id = :id"),
                {"url_hash": url_hash, "id": news_id},
            )
        db.flush()
    elif _is_sqlite(db):
        columns = list(NEWS_INSERT_COLUMNS)
        if has_hash and url_hash:
            columns.append("source_url_hash")
        placeholders = ", ".join(f":{name}" for name in columns)
        result = db.execute(
            text(f"INSERT INTO news ({', '.join(columns)}) VALUES ({placeholders})"),
            params,
        )
        news_id = int(result.lastrowid)
        created = True
    else:
        hashed = bool(has_hash and url_hash)
        result = db.execute(
            _UPSERT_NEWS_SQL if hashed else _UPSERT_NEWS_SQL_NO_HASH, params
        )
        rowcount = int(getattr(result, "rowcount", 0) or 0)
        db.flush()
        news_id = _find_saved_id(db, prepared, hashed)
        # MariaDB: INSERT ... ON DUPLICATE KEY UPDATE ⇒ 1 = thêm mới, 2/0 = cập nhật.
        created = rowcount == 1

    if news_id is None:
        return {"news_id": None, "created": False, "notify_enqueued": False}

    _save_attachments(
        db,
        news_id,
        attachments or [],
        detail_fetched=detail_fetched,
        has_attachments=has_attachments,
    )

    notify_enqueued = False
    if (
        created
        and enqueue_notify
        and has_notify_queue
        and is_recent_news(
            prepared.get("published_at"), max_notify_age_hours, now=stamp
        )
    ):
        notify_enqueued = enqueue_news_notify(db, news_id, now=stamp)

    return {
        "news_id": news_id,
        "created": bool(created),
        "notify_enqueued": bool(notify_enqueued),
    }


_DEADLOCK_TOKENS = (
    "deadlock",
    "lock wait timeout",
    "try restarting transaction",
    "1213",
    "1205",
)


def is_deadlock_error(exc: Exception) -> bool:
    """Lỗi deadlock/lock-wait của InnoDB — thao tác idempotent nên thử lại an toàn."""
    message = str(getattr(exc, "orig", exc)).lower()
    return any(token in message for token in _DEADLOCK_TOKENS)


def ingest_news_item_with_retry(
    db: Session, *, attempts: int = 3, **kwargs: Any
) -> dict[str, Any]:
    """``ingest_news_item`` + commit, tự thử lại khi 2 collector gửi trùng URL.

    Hai tiến trình cùng ingest 1 ``source_url_hash`` có thể gặp deadlock InnoDB;
    vì thao tác idempotent theo hash nên thử lại là an toàn (kết quả cuối cùng:
    1 tin, 1 dòng hàng đợi thông báo).
    """
    last_error: Exception | None = None
    for attempt in range(1, max(1, int(attempts)) + 1):
        try:
            outcome = ingest_news_item(db, **kwargs)
            db.commit()
            return outcome
        except OperationalError as exc:
            db.rollback()
            last_error = exc
            if is_deadlock_error(exc) and attempt < attempts:
                time.sleep(0.05 * attempt)
                continue
            raise
    raise last_error if last_error else RuntimeError("ingest retry failed")


# ------------------------------------------------------------------ notify
def notify_new_news(news_ids: Iterable[int], *, sender=None) -> dict[str, int]:
    """Gọi lớp thông báo cho **tin mới** (sau khi dữ liệu đã commit).

    - Chỉ dùng cho tin mới; **không** gọi khi admin chỉnh sửa tin (ADMIN04).
    - Lỗi gửi thông báo **không** làm hỏng dữ liệu tin đã lưu (chỉ log lại).
    """
    ids = [int(value) for value in news_ids if value]
    result = {"total": len(ids), "notified": 0, "failed": 0}
    if not ids:
        return result
    if sender is None:  # pragma: no cover - import trễ để giữ ranh giới lớp
        from app.scripts.check_news_notifications import send_news_notification

        sender = send_news_notification
    for news_id in ids:
        try:
            sender(news_id)
            result["notified"] += 1
        except Exception:  # noqa: BLE001
            result["failed"] += 1
            logger.exception("Lỗi gửi thông báo news_id=%s", news_id)
    return result


__all__ = [
    "CAFEF_NEWS_TYPE_SLUGS",
    "NEWS_INSERT_COLUMNS",
    "NEWS_SYMBOL_MAX_LENGTH",
    "QUEUE_STATUS_DONE",
    "QUEUE_STATUS_FAILED",
    "QUEUE_STATUS_PENDING",
    "QUEUE_STATUS_PROCESSING",
    "QUEUE_STATUS_SKIPPED",
    "dedupe_collected_items",
    "enqueue_news_notify",
    "fit_symbol_list",
    "ingest_news_item",
    "ingest_news_item_with_retry",
    "is_deadlock_error",
    "is_recent_news",
    "load_news_index",
    "make_url_hash",
    "merge_symbol_lists",
    "missing_categories",
    "normalize_url",
    "notify_new_news",
    "resolve_category_map",
    "save_news_item",
    "table_exists",
    "utcnow_naive",
]
