"""MariaDB thật — ADMIN04 (TASK 01–05): tin tức, danh mục, tài liệu, cảnh báo,
thông báo và lớp lưu trữ ``news_ingest``.

Chạy trên ``stockmate_test`` (guard loopback + prefix test). Dữ liệu được
``clean_db`` dọn trước mỗi test. Mọi SQL đều tương thích MariaDB 10.1.48.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.core.security import password_hash
from app.models.models import User
from app.services.admin_alerts import (
    get_admin_price_alert_detail,
    get_admin_price_alerts_summary,
    list_admin_price_alerts,
)
from app.services.admin_common import AdminActionError
from app.services.admin_documents import (
    check_document_links,
    get_admin_documents_summary,
    list_admin_documents,
)
from app.services.admin_news import (
    get_admin_news_detail,
    get_admin_news_facets,
    list_admin_news,
    list_admin_news_duplicates,
    update_admin_news,
)
from app.services.admin_news_categories import (
    create_admin_news_category,
    list_admin_news_categories,
    update_admin_news_category,
)
from app.services.admin_notifications import (
    get_admin_notification_detail,
    get_admin_notifications_summary,
    list_admin_notifications,
)
from app.services.news_ingest import (
    load_news_index,
    make_url_hash,
    normalize_url,
    save_news_item,
)

PWD = "UserSecret123!"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _insert_admin(engine, username: str = "adm_maria04") -> User:
    from sqlalchemy.orm import sessionmaker

    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = factory()
    try:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=password_hash.hash(PWD),
            full_name=username,
            role="admin",
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        db.expunge(user)
        return user
    finally:
        db.close()


def _insert_user_row(engine, username: str, *, role: str = "user") -> int:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash, full_name, role, "
            "is_active) VALUES (%s, %s, %s, %s, %s, 1)",
            (
                username,
                f"{username}@example.com",
                password_hash.hash(PWD),
                username,
                role,
            ),
        )
        return int(
            conn.exec_driver_sql(
                "SELECT id FROM users WHERE username = %s", (username,)
            ).scalar()
        )


def _insert_category(engine, name: str, slug: str, *, is_active: int = 1) -> int:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO news_categories (name, slug, description, is_active) "
            "VALUES (%s, %s, %s, %s)",
            (name, slug, f"Mô tả {name}", is_active),
        )
        return int(
            conn.exec_driver_sql(
                "SELECT id FROM news_categories WHERE slug = %s", (slug,)
            ).scalar()
        )


def _insert_news(
    engine,
    *,
    title: str,
    stock_symbol: str | None,
    category_id: int | None = None,
    source: str = "CafeF",
    source_url: str | None = None,
    published_at: datetime | None = None,
    content: str | None = "<p>Nội dung</p>",
    hash_value: str | None = None,
) -> int:
    published = published_at or _utcnow()
    url = source_url or f"https://cafef.vn/{abs(hash(title))}.chn"
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO news (category_id, stock_symbol, title, summary, content, "
            "source, source_url, source_url_hash, source_name, published_at, "
            "thumbnail_url, content_type, cafef_news_type) VALUES (%s, %s, %s, %s, "
            "%s, %s, %s, %s, %s, %s, %s, %s, 1)",
            (
                category_id,
                stock_symbol,
                title,
                "Tóm tắt",
                content,
                source,
                url,
                hash_value if hash_value is not None else f"h-{abs(hash(url))}"[:64],
                "CafeF",
                published.strftime("%Y-%m-%d %H:%M:%S"),
                "https://cafef.vn/thumb.jpg",
                "article",
            ),
        )
        return int(
            conn.exec_driver_sql(
                "SELECT id FROM news WHERE source_url = %s", (url,)
            ).scalar()
        )


def _insert_attachment(
    engine,
    news_id: int,
    file_name: str,
    file_url: str | None,
    file_type: str = "pdf",
) -> int:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO news_attachments (news_id, file_name, file_url, file_type) "
            "VALUES (%s, %s, %s, %s)",
            (news_id, file_name, file_url, file_type),
        )
        return int(
            conn.exec_driver_sql(
                "SELECT MAX(id) FROM news_attachments WHERE news_id = %s", (news_id,)
            ).scalar()
        )


def _ingest_item(url: str, *, title: str = "Tin FPT", symbol: str = "FPT") -> dict:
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
        "published_at": _utcnow(),
        "thumbnail_url": None,
        "content_type": "article",
        "cafef_news_type": 1,
    }


def test_news_ingest_upsert_with_hash_and_attachments_on_mariadb(
    clean_db, maria_engine, maria_session_factory
):
    category_id = _insert_category(maria_engine, "Tất cả", "tat-ca")
    db = maria_session_factory()
    try:
        url = "https://cafef.vn/tin-fpt-mariadb.chn"
        item = _ingest_item(url)
        news_id = save_news_item(
            db,
            item=item,
            category_id=category_id,
            content="<p>Nội dung thật</p>",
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
        key = normalize_url(url)
        assert key in index
        assert index[key]["id"] == news_id
        assert index[key]["attachment_count"] == 1
        assert index[key]["content"] == "<p>Nội dung thật</p>"

        # Lưu lại cùng URL ⇒ ON DUPLICATE KEY UPDATE theo source_url_hash.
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

        total = int(db.execute(text("SELECT COUNT(*) FROM news")).scalar() or 0)
        assert total == 1

        title, content = db.execute(
            text("SELECT title, content FROM news WHERE id = :id"), {"id": news_id}
        ).one()
        assert title == "Tin FPT (cập nhật)"
        assert content == "<p>Nội dung thật</p>"  # COALESCE giữ nội dung cũ

        # Lưu URL khác ⇒ thêm bản ghi mới.
        other = save_news_item(
            db,
            item=_ingest_item("https://cafef.vn/tin-mwg-mariadb.chn", symbol="MWG"),
            category_id=category_id,
            content=None,
            source_name=None,
            attachments=[],
            has_hash=True,
            has_attachments=True,
            detail_fetched=False,
        )
        db.commit()
        assert other is not None and other != news_id
        assert int(db.execute(text("SELECT COUNT(*) FROM news")).scalar() or 0) == 2
    finally:
        db.close()


def _seed_news(clean_db, engine) -> dict[str, int]:
    company = _insert_category(engine, "Doanh nghiệp", "doanh-nghiep")
    dividend = _insert_category(engine, "Trả cổ tức", "tra-co-tuc")
    now = _utcnow()
    ids = {
        "category": company,
        "dividend": dividend,
        "fpt": _insert_news(
            engine,
            title="FPT báo lãi quý III tăng trưởng",
            stock_symbol="FPT",
            category_id=company,
            published_at=now - timedelta(days=1),
        ),
        "multi": _insert_news(
            engine,
            title="Tin chung FPT và MWG",
            stock_symbol="FPT,MWG",
            category_id=dividend,
            published_at=now - timedelta(days=2),
        ),
        "other_source": _insert_news(
            engine,
            title="Tin từ nguồn khác",
            stock_symbol="FPT",
            category_id=dividend,
            source="VNExpress",
            source_url="https://vnexpress.net/tin-kinh-te.chn",
            published_at=now - timedelta(days=10),
        ),
        "duplicate": _insert_news(
            engine,
            title="FPT báo lãi quý III tăng trưởng",
            stock_symbol="FPT",
            category_id=company,
            source_url="https://cafef.vn/ban-sao.chn",
            published_at=now - timedelta(days=1),
        ),
    }
    return ids


def test_admin_news_list_filters_duplicates_and_audit_update_on_mariadb(
    clean_db, maria_engine, maria_session_factory
):
    ids = _seed_news(clean_db, maria_engine)
    admin = _insert_admin(maria_engine)
    now = _utcnow()
    db = maria_session_factory()
    try:
        listing = list_admin_news(db, page=1, page_size=20)
        assert listing["total"] == 4
        assert listing["visibility_supported"] is False

        by_symbol = list_admin_news(db, symbol="FPT")
        assert by_symbol["total"] == 4

        by_symbol_mwg = list_admin_news(db, symbol="MWG")
        assert by_symbol_mwg["total"] == 1

        by_search = list_admin_news(db, search="nguồn khác")
        assert [row["id"] for row in by_search["items"]] == [ids["other_source"]]

        by_category = list_admin_news(db, category_id=ids["dividend"])
        assert by_category["total"] == 2

        by_source = list_admin_news(db, source="VNExpress")
        assert by_source["total"] == 1

        by_date = list_admin_news(
            db,
            date_from=(now - timedelta(days=2)).date(),
            date_to=now.date(),
        )
        assert by_date["total"] == 3

        # Phát hiện trùng theo (tiêu đề, ngày đăng).
        duplicated = list_admin_news(db, search="FPT báo lãi")
        assert duplicated["total"] == 2
        assert all(item["duplicate"] for item in duplicated["items"])
        assert all(
            "title_published_date" in item["duplicate_flags"]
            for item in duplicated["items"]
        )

        groups = list_admin_news_duplicates(db, kind="title_published_date")
        assert groups["title_groups"] == 1
        assert groups["groups"][0]["count"] == 2

        facets = get_admin_news_facets(db)
        assert {row["value"] for row in facets["sources"]} == {"CafeF", "VNExpress"}
        assert any(row["value"] == "FPT,MWG" for row in facets["symbols"])

        detail = get_admin_news_detail(db, ids["fpt"])
        assert detail["content"] == "<p>Nội dung</p>"
        assert [peer["id"] for peer in detail["duplicates"]["by_title_published_date"]] == [
            ids["duplicate"]
        ]

        result = update_admin_news(
            db,
            admin=admin,
            news_id=ids["fpt"],
            fields={
                "title": "FPT báo lãi quý III (đã cập nhật)",
                "category_id": ids["dividend"],
                "source_url": "https://evil.example/hack",
            },
            ip_address="127.0.0.1",
        )
        assert result["changed"] is True
        assert result["notification_triggered"] is False
        assert sorted(result["changed_fields"]) == ["category_id", "title"]
        assert result["news"]["source_url"].startswith("https://cafef.vn/")

        audit = db.execute(
            text(
                "SELECT action, admin_username, target_username, details "
                "FROM admin_audit_logs ORDER BY id DESC LIMIT 1"
            )
        ).one()
        assert audit[0] == "news.update"
        assert audit[1] == "adm_maria04"
        assert audit[2] == "FPT"
        assert "FPT báo lãi quý III tăng trưởng" in (audit[3] or "")

        # Không gửi thông báo ⇒ bảng news_push_logs vẫn rỗng.
        assert int(db.execute(text("SELECT COUNT(*) FROM news_push_logs")).scalar() or 0) == 0
    finally:
        db.close()


def test_admin_news_categories_create_update_on_mariadb(
    clean_db, maria_engine, maria_session_factory
):
    admin = _insert_admin(maria_engine)
    db = maria_session_factory()
    try:
        created = create_admin_news_category(
            db,
            admin=admin,
            fields={"name": "Trả cổ tức", "description": "Tin trả cổ tức"},
            ip_address="127.0.0.1",
        )
        assert created["category"]["slug"] == "tra-co-tuc"
        category_id = created["category"]["id"]

        with pytest.raises(AdminActionError) as duplicate:
            create_admin_news_category(
                db, admin=admin, fields={"name": "Khác", "slug": "tra-co-tuc"}
            )
        assert duplicate.value.status_code == 409

        updated = update_admin_news_category(
            db,
            admin=admin,
            category_id=category_id,
            fields={"is_active": False, "name": "Trả cổ tức (mới)"},
            ip_address="127.0.0.1",
        )
        assert updated["changed"] is True
        assert sorted(updated["changed_fields"]) == ["is_active", "name"]

        listing = list_admin_news_categories(db)
        assert listing["total"] == 1
        assert listing["items"][0]["is_active"] is False
        assert list_admin_news_categories(db, include_inactive=False)["total"] == 0

        actions = [
            row[0]
            for row in db.execute(
                text("SELECT action FROM admin_audit_logs ORDER BY id ASC")
            ).all()
        ]
        assert actions == ["news_category.create", "news_category.update"]
    finally:
        db.close()


def test_admin_documents_and_link_check_on_mariadb(
    clean_db, maria_engine, maria_session_factory
):
    fpt = _insert_news(maria_engine, title="FPT công bố BCTC", stock_symbol="FPT")
    multi = _insert_news(maria_engine, title="Tin chung", stock_symbol="FPT,MWG")
    valid_id = _insert_attachment(
        maria_engine, fpt, "BCTC-FPT-2025.pdf", "https://cafef.vn/du-lieu/bctc-fpt.pdf"
    )
    _insert_attachment(
        maria_engine, multi, "BCTC-MWG-2025.pdf", "https://www.cafef.vn/bctc-mwg.pdf"
    )
    unsafe_id = _insert_attachment(
        maria_engine, fpt, "lạ.pdf", "https://evil.example/lạ.pdf"
    )
    _insert_attachment(maria_engine, fpt, "thiếu-url.pdf", None)
    _insert_attachment(
        maria_engine, 999999, "mồ-côi.pdf", "https://cafef.vn/du-lieu/mo-coi.pdf"
    )

    db = maria_session_factory()
    try:
        listing = list_admin_documents(db, symbol="FPT")
        assert listing["total"] == 4
        by_id = {row["id"]: row for row in listing["items"]}
        assert by_id[valid_id]["link_ok"] is True
        assert by_id[valid_id]["proxy_url"].startswith("/api/stocks/FPT/documents/pdf?url=")
        assert "host_not_allowed" in by_id[unsafe_id]["link_issues"]

        mwg = list_admin_documents(db, symbol="MWG")
        assert mwg["total"] == 1

        summary = get_admin_documents_summary(db)
        assert summary["total"] == 5
        assert summary["missing_url"] == 1
        assert summary["unsafe_links"] == 2
        assert summary["orphan_attachments"] == 1
        assert summary["network_checked"] is False

        check = check_document_links(db, limit=50)
        assert check["checked"] == 5
        assert check["ok"] == 2
        assert check["orphan"] == 1
        assert check["network_verified"] == 0
        assert check["verify_requested"] is False
    finally:
        db.close()


def _insert_stock(engine, symbol: str, name: str, current_price: float) -> int:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO stocks (symbol, name, exchange, status, current_price, "
            "reference_price) VALUES (%s, %s, 'HOSE', 'active', %s, %s)",
            (symbol, name, current_price, current_price),
        )
        return int(
            conn.exec_driver_sql(
                "SELECT id FROM stocks WHERE symbol = %s", (symbol,)
            ).scalar()
        )


def _seed_alerts_and_notifications(engine) -> dict[str, int]:
    alice = _insert_user_row(engine, "alice_maria04")
    bob = _insert_user_row(engine, "bob_maria04")
    stock_id = _insert_stock(engine, "FPT", "Công ty FPT", 24500.0)
    now = _utcnow()
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO stock_prices (stock_id, trading_date, open_price, "
            "high_price, low_price, close_price, volume) VALUES (%s, %s, 24, 24.5, "
            "23.5, 24, 1000)",
            (stock_id, (now - timedelta(days=1)).date().isoformat()),
        )
        conn.exec_driver_sql(
            "INSERT INTO price_alerts (user_id, symbol, target_price, direction, "
            "is_enabled, is_triggered, created_at, updated_at) VALUES "
            "(%s, 'FPT', 25000, 'DOWN', 1, 0, %s, %s)",
            (alice, now, now),
        )
        alice_alert = int(
            conn.exec_driver_sql(
                "SELECT MAX(id) FROM price_alerts WHERE user_id = %s", (alice,)
            ).scalar()
        )
        conn.exec_driver_sql(
            "INSERT INTO price_alerts (user_id, symbol, target_price, direction, "
            "is_enabled, is_triggered, triggered_at, created_at, updated_at) VALUES "
            "(%s, 'FPT', 20000, 'DOWN', 1, 1, %s, %s, %s)",
            (bob, now, now, now),
        )
        bob_alert = int(
            conn.exec_driver_sql(
                "SELECT MAX(id) FROM price_alerts WHERE user_id = %s", (bob,)
            ).scalar()
        )
        conn.exec_driver_sql(
            "INSERT INTO notifications (user_id, alert_id, symbol, "
            "notification_type, title, message, current_price, target_price, "
            "is_read, push_status, push_sent_at, push_attempts, push_ticket_id, "
            "push_receipt_status, created_at) VALUES "
            "(%s, %s, 'FPT', 'PRICE', 'FPT giảm', 'FPT giảm tới mục tiêu', 24000, "
            "25000, 0, 'sent', %s, 1, 'ticket-1', 'ok', %s)",
            (alice, alice_alert, now, now),
        )
        conn.exec_driver_sql(
            "INSERT INTO notifications (user_id, alert_id, symbol, "
            "notification_type, title, message, current_price, target_price, "
            "is_read, push_status, push_attempts, push_receipt_status, created_at) "
            "VALUES (%s, %s, 'FPT', 'PRICE', 'FPT giảm', 'FPT giảm tới mục tiêu', "
            "24000, 20000, 0, 'failed', 3, 'error', %s)",
            (bob, bob_alert, now),
        )
        conn.exec_driver_sql(
            "INSERT INTO push_devices (user_id, expo_push_token, platform, "
            "device_name, is_active, created_at, updated_at) VALUES "
            "(%s, 'ExponentPushToken[maria04-secret]', 'android', 'Phone', 1, %s, %s)",
            (alice, now, now),
        )
        conn.exec_driver_sql(
            "INSERT INTO news_push_logs (user_id, news_id, status, attempts) "
            "VALUES (%s, 1, 'sent', 1)",
            (alice,),
        )
    return {"alice": alice, "bob": bob, "alice_alert": alice_alert, "bob_alert": bob_alert}


def test_admin_alerts_and_notifications_on_mariadb(
    clean_db, maria_engine, maria_session_factory
):
    ids = _seed_alerts_and_notifications(maria_engine)
    db = maria_session_factory()
    try:
        alerts_summary = get_admin_price_alerts_summary(db)
        assert alerts_summary["total"] == 2
        assert alerts_summary["enabled"] == 2
        assert alerts_summary["triggered"] == 1
        assert alerts_summary["notifications"]["sent"] == 1
        assert alerts_summary["notifications"]["failed"] == 1
        # Receipt chỉ tính cho thông báo đã gửi thành công (push_status='sent').
        assert alerts_summary["notifications"]["receipt_ok"] == 1
        assert alerts_summary["notifications"]["receipt_error"] == 0
        assert alerts_summary["read_only"] is True
        assert alerts_summary["target_price_immutable"] is True
        assert "ExponentPushToken" not in str(alerts_summary)

        listing = list_admin_price_alerts(db, symbol="FPT")
        assert listing["total"] == 2
        by_id = {row["id"]: row for row in listing["items"]}
        assert by_id[ids["alice_alert"]]["username"] == "alice_maria04"
        assert by_id[ids["alice_alert"]]["notifications_count"] == 1
        assert by_id[ids["alice_alert"]]["last_push_status"] == "sent"
        assert by_id[ids["alice_alert"]]["target_price"] == 25000.0

        detail = get_admin_price_alert_detail(db, ids["bob_alert"])
        assert detail["alert"]["username"] == "bob_maria04"
        assert detail["notifications"][0]["push_status"] == "failed"
        assert detail["notifications"][0]["push_attempts"] == 3
        assert detail["price_context"]["name"] == "Công ty FPT"
        assert detail["price_context"]["latest_close_price"] == 24.0
        assert detail["read_only"] is True
        assert detail["target_price_immutable"] is True

        notif_summary = get_admin_notifications_summary(db)
        assert notif_summary["total"] == 2
        assert notif_summary["tokens_exposed"] is False
        assert notif_summary["receipt_status"]["ok"] == 1
        assert notif_summary["receipt_status"]["error"] == 0
        assert notif_summary["devices"]["active"] == 1
        assert notif_summary["devices"]["by_platform"] == [
            {"value": "android", "count": 1}
        ]
        assert notif_summary["news_push_logs"]["sent"] == 1
        assert notif_summary["dedupe"]["news_push_log_duplicate_groups"] == 0
        assert "ExponentPushToken" not in str(notif_summary)

        notifications = list_admin_notifications(db, push_status="failed")
        assert notifications["total"] == 1
        item = notifications["items"][0]
        assert item["username"] == "bob_maria04"
        assert item["has_ticket"] is False
        assert "push_ticket_id" not in item
        assert "ExponentPushToken" not in str(notifications)

        single = get_admin_notification_detail(db, item["id"])
        assert single["device_stats"]["active"] == 0
        assert single["user"]["username"] == "bob_maria04"
        assert single["has_ticket"] is False
        assert "ticket-1" not in str(single)

        # Lọc theo người dùng + trạng thái cảnh báo.
        assert list_admin_price_alerts(db, user_id=ids["alice"])["total"] == 1
        assert list_admin_price_alerts(db, status="triggered")["total"] == 1
    finally:
        db.close()
