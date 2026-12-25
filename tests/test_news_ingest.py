"""Lớp lưu trữ tin tức — ADMIN04 / TASK 05 (offline SQLite in-memory).

Kiểm tra phần **thuần** (chuẩn hoá URL, gộp mã, loại trùng) và phần **ghi DB**
(index tin đã có, upsert tin + tệp đính kèm, gọi thông báo tách riêng) để bảo
đảm ranh giới: thu thập / lưu trữ / notification không trộn vào nhau.
"""

from __future__ import annotations

import db_factory
from sqlalchemy import text

from app.services.news_ingest import (
    dedupe_collected_items,
    load_news_index,
    make_url_hash,
    merge_symbol_lists,
    missing_categories,
    normalize_url,
    notify_new_news,
    resolve_category_map,
    save_news_item,
)


def _factory():
    engine = db_factory.create_sqlite_engine()
    return db_factory.create_session_factory(engine)


def test_normalize_url_strips_tracking_and_hash_is_stable():
    raw = "https://cafef.vn/tin-fpt.chn?utm_source=x&utm_medium=y&id=123#frag"
    normalized = normalize_url(raw)
    assert normalized == "https://cafef.vn/tin-fpt.chn?id=123"
    assert normalize_url("/tin-fpt.chn") == "https://cafef.vn/tin-fpt.chn"
    assert make_url_hash(normalized) == make_url_hash(normalized)
    assert len(make_url_hash(normalized)) == 64


def test_merge_symbol_lists_and_dedupe_collected_items():
    assert merge_symbol_lists("FPT", "MWG") == "FPT,MWG"
    assert merge_symbol_lists("FPT,MWG", "FPT") == "FPT,MWG"
    assert merge_symbol_lists(None, "FPT") == "FPT"
    assert merge_symbol_lists(None, None) is None

    url = "https://cafef.vn/tin-chung.chn"
    items = [
        {
            "stock_symbol": "FPT",
            "title": "Tin chung",
            "summary": None,
            "source_url": url,
            "source_url_hash": make_url_hash(url),
            "cafef_news_type": 1,
        },
        {
            "stock_symbol": "MWG",
            "title": "Tin chung",
            "summary": "Tóm tắt từ MWG",
            "source_url": url,
            "source_url_hash": make_url_hash(url),
            "cafef_news_type": 1,
        },
    ]
    merged = dedupe_collected_items(items)
    assert len(merged) == 1
    assert merged[0]["stock_symbol"] == "FPT,MWG"
    assert merged[0]["summary"] == "Tóm tắt từ MWG"


def _insert_categories(db):
    db.execute(
        text(
            "INSERT INTO news_categories (name, slug, is_active) "
            "VALUES ('Tất cả', 'tat-ca', 1), ('Ẩn', 'an-danh', 0)"
        )
    )
    db.commit()


def test_resolve_category_map_and_missing_categories():
    factory = _factory()
    db = factory()
    try:
        _insert_categories(db)
        category_map = resolve_category_map(db)
        # Chỉ danh mục đang bật mới được dùng khi đồng bộ tin.
        assert list(category_map) == ["tat-ca"]
        assert missing_categories(category_map, ["tat-ca", "tra-co-tuc"]) == [
            "tra-co-tuc"
        ]
        assert missing_categories(category_map, ["tat-ca"]) == []
    finally:
        db.close()


def _item(url: str, *, symbol: str = "FPT", title: str = "Tin FPT") -> dict:
    return {
        "category_id": 1,
        "stock_symbol": symbol,
        "title": title,
        "summary": "Tóm tắt",
        "content": None,
        "source": "CafeF",
        "source_url": url,
        "source_url_hash": make_url_hash(url),
        "source_name": None,
        "published_at": "2026-12-19 08:00:00",
        "thumbnail_url": None,
        "content_type": "article",
        "cafef_news_type": 1,
    }


def test_load_news_index_and_save_news_item_upsert_with_attachments():
    factory = _factory()
    db = factory()
    try:
        _insert_categories(db)
        category_map = resolve_category_map(db)
        category_id = category_map["tat-ca"]

        assert load_news_index(db) == {}

        url = "https://cafef.vn/tin-fpt.chn"
        item = _item(url)
        news_id = save_news_item(
            db,
            item=item,
            category_id=category_id,
            content="<p>Nội dung</p>",
            source_name="CafeF",
            attachments=[
                {
                    "file_name": "bctc.pdf",
                    "file_url": "https://cafef.vn/bctc.pdf",
                    "file_type": "pdf",
                }
            ],
            has_hash=True,
            has_attachments=True,
            detail_fetched=True,
        )
        db.commit()
        assert news_id is not None

        index = load_news_index(db)
        assert list(index) == [normalize_url(url)]
        assert index[normalize_url(url)]["id"] == news_id
        assert index[normalize_url(url)]["content"] == "<p>Nội dung</p>"
        assert index[normalize_url(url)]["attachment_count"] == 1

        # Lưu lại cùng URL ⇒ cập nhật (không tạo bản ghi trùng), giữ id cũ.
        updated = save_news_item(
            db,
            item={**item, "title": "Tin FPT (cập nhật)"},
            category_id=category_id,
            content=None,
            source_name=None,
            attachments=[],
            has_hash=True,
            has_attachments=True,
            detail_fetched=False,
        )
        db.commit()
        assert updated == news_id

        rows = db.execute(
            text("SELECT title, content FROM news WHERE id = :id"), {"id": news_id}
        ).all()
        assert len(rows) == 1
        assert rows[0][0] == "Tin FPT (cập nhật)"
        # COALESCE: không ghi đè nội dung cũ bằng NULL.
        assert rows[0][1] == "<p>Nội dung</p>"

        attachments = db.execute(
            text("SELECT COUNT(*) FROM news_attachments WHERE news_id = :id"),
            {"id": news_id},
        ).scalar()
        assert int(attachments or 0) == 1
    finally:
        db.close()


def test_notify_new_news_calls_sender_and_counts_failures():
    calls: list[int] = []

    def _sender(news_id: int):
        calls.append(news_id)
        if news_id == 2:
            raise RuntimeError("push lỗi (test)")

    result = notify_new_news([1, 2, 3], sender=_sender)
    assert calls == [1, 2, 3]
    assert result == {"total": 3, "notified": 2, "failed": 1}

    assert notify_new_news([], sender=_sender) == {
        "total": 0,
        "notified": 0,
        "failed": 0,
    }
