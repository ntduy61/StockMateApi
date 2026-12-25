"""Quản lý tin tức — ADMIN04 / TASK 01 (offline SQLite in-memory).

Kiểm tra: phân quyền backend, danh sách/tìm kiếm/lọc/phân trang từ dữ liệu thật,
chi tiết, sửa thông tin được phép (audit cùng transaction), phát hiện tin trùng,
không xóa cứng, và **không gửi lại thông báo khi chỉnh sửa tin**.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from app.core.security import create_access_token, password_hash
from app.models.models import AdminAuditLog, User
from app.services.session_service import create_session

PWD = "UserSecret123!"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _insert_user(factory, username: str, *, role: str = "user") -> int:
    db = factory()
    try:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=password_hash.hash(PWD),
            full_name=username,
            role=role,
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return int(user.id)
    finally:
        db.close()


def _token_for(factory, username: str) -> str:
    db = factory()
    try:
        user = db.scalar(select(User).where(User.username == username))
        assert user is not None
        session, _raw = create_session(
            db, user, device_name="Test Device", user_agent="pytest", ip_address="127.0.0.1"
        )
        return create_access_token(user, session_id=int(session.id))
    finally:
        db.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _insert_category(factory, name: str, slug: str, *, is_active: int = 1) -> int:
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO news_categories (name, slug, description, is_active) "
                "VALUES (:name, :slug, :description, :is_active)"
            ),
            {
                "name": name,
                "slug": slug,
                "description": f"Mô tả {name}",
                "is_active": is_active,
            },
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def _insert_news(
    factory,
    *,
    title: str,
    stock_symbol: str | None = "FPT",
    category_id: int | None = None,
    source: str = "CafeF",
    source_url: str | None = None,
    published_at: datetime | None = None,
    content: str | None = "<p>Nội dung</p>",
    summary: str | None = "Tóm tắt",
    content_type: str = "article",
) -> int:
    published = published_at or _utcnow()
    url = source_url or f"https://cafef.vn/{abs(hash(title))}.chn"
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO news (category_id, stock_symbol, title, summary, content, "
                "source, source_url, source_url_hash, source_name, published_at, "
                "thumbnail_url, content_type, cafef_news_type, created_at, updated_at) "
                "VALUES (:category_id, :stock_symbol, :title, :summary, :content, "
                ":source, :source_url, :hash, :source_name, :published_at, "
                ":thumbnail, :content_type, 1, :now, :now)"
            ),
            {
                "category_id": category_id,
                "stock_symbol": stock_symbol,
                "title": title,
                "summary": summary,
                "content": content,
                "source": source,
                "source_url": url,
                "hash": f"hash-{abs(hash(url))}",
                "source_name": "CafeF",
                "published_at": published,
                "thumbnail": "https://cafef.vn/thumb.jpg",
                "content_type": content_type,
                "now": published,
            },
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def _insert_attachment(factory, news_id: int, file_name: str, file_url: str) -> int:
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO news_attachments (news_id, file_name, file_url, file_type) "
                "VALUES (:news_id, :file_name, :file_url, 'pdf')"
            ),
            {"news_id": news_id, "file_name": file_name, "file_url": file_url},
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def _audit_rows(factory) -> list[AdminAuditLog]:
    db = factory()
    try:
        return list(db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id)).all())
    finally:
        db.close()


NEWS_ENDPOINTS = [
    ("get", "/api/admin/news", {}),
    ("get", "/api/admin/news/facets", {}),
    ("get", "/api/admin/news/duplicates", {}),
    ("get", "/api/admin/news/1", {}),
    ("patch", "/api/admin/news/1", {"json": {"title": "Hacked"}}),
]


def test_admin_news_endpoints_require_authentication(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_news_anon", role="admin")
    for method, path, kwargs in NEWS_ENDPOINTS:
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 401, f"{method.upper()} {path}: {response.status_code}"


def test_admin_news_endpoints_forbid_normal_user(api_client):
    client, factory = api_client
    _insert_user(factory, "plain_news_user", role="user")
    headers = _auth(_token_for(factory, "plain_news_user"))
    for method, path, kwargs in NEWS_ENDPOINTS:
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 403, f"{method.upper()} {path}: {response.status_code}"
        assert "items" not in response.text


def _seed_news(factory) -> dict[str, int]:
    cat_company = _insert_category(factory, "Doanh nghiệp", "doanh-nghiep")
    cat_dividend = _insert_category(factory, "Trả cổ tức", "tra-co-tuc")
    now = _utcnow()
    ids = {
        "category": cat_company,
        "dividend": cat_dividend,
        "fpt": _insert_news(
            factory,
            title="FPT báo lãi quý III tăng trưởng",
            stock_symbol="FPT",
            category_id=cat_company,
            published_at=now - timedelta(days=1),
        ),
        "mwg": _insert_news(
            factory,
            title="MWG mở thêm chuỗi bán lẻ",
            stock_symbol="MWG",
            category_id=cat_company,
            published_at=now - timedelta(days=2),
        ),
        "multi": _insert_news(
            factory,
            title="Tin chung FPT và MWG",
            stock_symbol="FPT,MWG",
            category_id=cat_dividend,
            source="CafeF",
            published_at=now - timedelta(days=3),
        ),
        "other_source": _insert_news(
            factory,
            title="Tin từ nguồn khác",
            stock_symbol="FPT",
            category_id=cat_dividend,
            source="VNExpress",
            source_url="https://vnexpress.net/tin-kinh-te.chn",
            published_at=now - timedelta(days=10),
        ),
    }
    return ids


def test_admin_list_news_returns_real_data_with_filters_and_paging(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_news_list", role="admin")
    ids = _seed_news(factory)
    headers = _auth(_token_for(factory, "adm_news_list"))

    response = client.get("/api/admin/news", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 4
    assert body["page"] == 1 and body["page_size"] == 20 and body["total_pages"] == 1
    assert body["visibility_supported"] is False
    assert [item["title"] for item in body["items"]][0] == "FPT báo lãi quý III tăng trưởng"
    item = body["items"][0]
    assert set(item) >= {
        "id",
        "category_id",
        "category_name",
        "stock_symbol",
        "title",
        "summary",
        "source",
        "source_name",
        "source_url",
        "published_at",
        "thumbnail_url",
        "content_type",
        "created_at",
        "updated_at",
        "has_content",
        "attachments_count",
        "duplicate",
        "duplicate_flags",
    }
    assert item["category_name"] == "Doanh nghiệp"
    assert item["has_content"] is True

    # Tìm kiếm theo tiêu đề (không phân biệt hoa/thường).
    by_search = client.get("/api/admin/news?search=chu%E1%BB%97i", headers=headers).json()
    assert [row["title"] for row in by_search["items"]] == ["MWG mở thêm chuỗi bán lẻ"]

    # Lọc theo mã cổ phiếu — khớp cả chuỗi nhiều mã "FPT,MWG".
    by_symbol = client.get("/api/admin/news?symbol=FPT", headers=headers).json()
    assert by_symbol["total"] == 3
    assert {row["stock_symbol"] for row in by_symbol["items"]} == {"FPT", "FPT,MWG"}

    by_symbol_mwg = client.get("/api/admin/news?symbol=MWG", headers=headers).json()
    assert by_symbol_mwg["total"] == 2

    # Lọc theo danh mục / nguồn / khoảng ngày đăng.
    by_category = client.get(
        f"/api/admin/news?category_id={ids['dividend']}", headers=headers
    ).json()
    assert by_category["total"] == 2

    by_source = client.get("/api/admin/news?source=VNExpress", headers=headers).json()
    assert [row["source"] for row in by_source["items"]] == ["VNExpress"]

    today = _utcnow().date()
    by_date = client.get(
        f"/api/admin/news?date_from={(today - timedelta(days=2)).isoformat()}"
        f"&date_to={today.isoformat()}",
        headers=headers,
    ).json()
    assert by_date["total"] == 2

    # Phân trang backend + sắp xếp.
    page1 = client.get(
        "/api/admin/news?page=1&page_size=2&sort_by=published_at&sort_order=desc",
        headers=headers,
    ).json()
    page2 = client.get(
        "/api/admin/news?page=2&page_size=2&sort_by=published_at&sort_order=desc",
        headers=headers,
    ).json()
    assert page1["total_pages"] == 2
    assert [row["id"] for row in page1["items"]] != [row["id"] for row in page2["items"]]
    assert [row["title"] for row in page2["items"]] == [
        "Tin chung FPT và MWG",
        "Tin từ nguồn khác",
    ]

    # Khoảng ngày ngược ⇒ 422.
    bad_range = client.get(
        "/api/admin/news?date_from=2026-12-10&date_to=2026-12-01", headers=headers
    )
    assert bad_range.status_code == 422

    # Trang vượt quá ⇒ danh sách rỗng, không lỗi.
    empty = client.get("/api/admin/news?page=99", headers=headers)
    assert empty.status_code == 200 and empty.json()["items"] == []


def test_admin_news_facets_reflect_real_data(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_news_facets", role="admin")
    ids = _seed_news(factory)
    headers = _auth(_token_for(factory, "adm_news_facets"))

    body = client.get("/api/admin/news/facets", headers=headers).json()
    categories = {row["value"]: row for row in body["categories"]}
    assert categories[ids["category"]]["label"] == "Doanh nghiệp"
    assert categories[ids["category"]]["count"] == 2
    assert categories[ids["dividend"]]["count"] == 2
    sources = {row["value"]: row["count"] for row in body["sources"]}
    assert sources["CafeF"] == 3 and sources["VNExpress"] == 1
    symbols = {row["value"] for row in body["symbols"]}
    assert {"FPT", "MWG", "FPT,MWG"} <= symbols
    assert body["total"] == 4


def test_admin_news_detail_includes_content_attachments_and_notify_summary(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_news_detail", role="admin")
    ids = _seed_news(factory)
    _insert_attachment(
        factory,
        ids["fpt"],
        "bao-cao-fpt.pdf",
        "https://cafef.vn/du-lieu/bao-cao-fpt.pdf",
    )
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO news_push_logs (user_id, news_id, status, attempts) "
                "VALUES (1, :news_id, 'sent', 1)"
            ),
            {"news_id": ids["fpt"]},
        )
        db.commit()
    finally:
        db.close()
    headers = _auth(_token_for(factory, "adm_news_detail"))

    response = client.get(f"/api/admin/news/{ids['fpt']}", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == ids["fpt"]
    assert body["content"] == "<p>Nội dung</p>"
    assert body["content_length"] == len("<p>Nội dung</p>")
    assert body["attachments_count"] == 1
    assert body["attachments"][0]["file_name"] == "bao-cao-fpt.pdf"
    assert body["notify"]["available"] is True
    assert body["notify"]["sent"] == 1
    assert body["visibility_supported"] is False
    assert "title" in body["editable_fields"]

    missing = client.get("/api/admin/news/999999", headers=headers)
    assert missing.status_code == 404


def test_admin_update_news_updates_allowed_fields_and_audits_without_notify(
    api_client, monkeypatch
):
    from app.scripts import check_news_notifications

    client, factory = api_client
    _insert_user(factory, "adm_news_update", role="admin")
    ids = _seed_news(factory)
    headers = _auth(_token_for(factory, "adm_news_update"))

    def _forbidden(*_args, **_kwargs):  # pragma: no cover - chỉ chạy khi bị gọi
        raise AssertionError("Không được gửi thông báo khi chỉnh sửa tin")

    monkeypatch.setattr(check_news_notifications, "send_news_notification", _forbidden)
    monkeypatch.setattr(check_news_notifications, "send_push_result", _forbidden)

    response = client.patch(
        f"/api/admin/news/{ids['fpt']}",
        json={
            "title": "FPT báo lãi quý III (đã cập nhật)",
            "summary": "Tóm tắt mới",
            "content": "<p>Nội dung mới</p>",
            "category_id": ids["dividend"],
            "stock_symbol": "fpt, mwg",
            "source_name": "CafeF",
            "published_at": "2026-12-01T08:30:00",
            "thumbnail_url": "https://cafef.vn/new-thumb.jpg",
            "content_type": "article",
            # Trường ngoài allowlist — phải bị bỏ qua.
            "source": "HACK",
            "source_url": "https://evil.example/abc",
            "source_url_hash": "hacked",
            "id": 123456,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] is True
    assert body["notification_triggered"] is False
    assert sorted(body["changed_fields"]) == [
        "category_id",
        "content",
        "published_at",
        "stock_symbol",
        "summary",
        "thumbnail_url",
        "title",
    ]
    news = body["news"]
    assert news["title"] == "FPT báo lãi quý III (đã cập nhật)"
    assert news["stock_symbol"] == "FPT,MWG"
    assert news["source"] == "CafeF"
    assert news["source_url"].startswith("https://cafef.vn/")
    assert news["category_id"] == ids["dividend"]
    assert news["published_at"] == "2026-12-01T08:30:00Z"

    rows = _audit_rows(factory)
    assert len(rows) == 1
    assert rows[0].action == "news.update"
    assert rows[0].admin_username == "adm_news_update"
    assert "FPT báo lãi quý III tăng trưởng" in (rows[0].details or "")

    # Gửi lại đúng dữ liệu hiện tại ⇒ không thay đổi, không ghi thêm audit.
    same = client.patch(
        f"/api/admin/news/{ids['fpt']}",
        json={"title": "FPT báo lãi quý III (đã cập nhật)"},
        headers=headers,
    )
    assert same.status_code == 200
    assert same.json()["changed"] is False
    assert len(_audit_rows(factory)) == 1


def test_admin_update_news_validates_input_and_audit_failure_rolls_back(
    api_client, monkeypatch
):
    from app.services import admin_news
    from app.services.admin_audit import AuditLogError

    client, factory = api_client
    _insert_user(factory, "adm_news_validate", role="admin")
    ids = _seed_news(factory)
    headers = _auth(_token_for(factory, "adm_news_validate"))

    empty_title = client.patch(
        f"/api/admin/news/{ids['mwg']}", json={"title": "   "}, headers=headers
    )
    assert empty_title.status_code == 400

    bad_symbol = client.patch(
        f"/api/admin/news/{ids['mwg']}",
        json={"stock_symbol": "fpt;drop"},
        headers=headers,
    )
    assert bad_symbol.status_code == 400

    bad_category = client.patch(
        f"/api/admin/news/{ids['mwg']}", json={"category_id": 999999}, headers=headers
    )
    assert bad_category.status_code == 400

    bad_thumb = client.patch(
        f"/api/admin/news/{ids['mwg']}",
        json={"thumbnail_url": "javascript:alert(1)"},
        headers=headers,
    )
    assert bad_thumb.status_code == 400

    bad_date = client.patch(
        f"/api/admin/news/{ids['mwg']}",
        json={"published_at": "hôm qua"},
        headers=headers,
    )
    assert bad_date.status_code == 400

    missing = client.patch(
        "/api/admin/news/999999", json={"title": "Không tồn tại"}, headers=headers
    )
    assert missing.status_code == 404
    assert _audit_rows(factory) == []

    def _boom(*_args, **_kwargs):
        raise AuditLogError("audit bắt buộc thất bại (test)")

    monkeypatch.setattr(admin_news, "record_admin_audit", _boom)
    failed = client.patch(
        f"/api/admin/news/{ids['mwg']}",
        json={"title": "Tên Không Được Lưu"},
        headers=headers,
    )
    assert failed.status_code == 503, failed.text

    db = factory()
    try:
        title = db.execute(
            text("SELECT title FROM news WHERE id = :id"), {"id": ids["mwg"]}
        ).scalar()
        assert title == "MWG mở thêm chuỗi bán lẻ"
    finally:
        db.close()
    assert _audit_rows(factory) == []


def test_admin_news_detects_duplicates_and_cannot_hard_delete(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_news_dup", role="admin")
    ids = _seed_news(factory)
    now = _utcnow()
    duplicate_title_id = _insert_news(
        factory,
        title="FPT báo lãi quý III tăng trưởng",
        stock_symbol="FPT",
        source_url="https://cafef.vn/another-url.chn",
        published_at=now - timedelta(days=1),
    )
    headers = _auth(_token_for(factory, "adm_news_dup"))

    listing = client.get(
        "/api/admin/news?search=FPT%20b%C3%A1o%20l%C3%A3i", headers=headers
    )
    assert listing.status_code == 200
    items = listing.json()["items"]
    assert len(items) == 2
    assert all(item["duplicate"] is True for item in items)
    assert all("title_published_date" in item["duplicate_flags"] for item in items)

    duplicates = client.get(
        "/api/admin/news/duplicates?kind=title_published_date", headers=headers
    )
    assert duplicates.status_code == 200, duplicates.text
    dup_body = duplicates.json()
    assert dup_body["title_groups"] == 1
    assert dup_body["groups"][0]["count"] == 2
    assert dup_body["read_only"] is True
    group_ids = {row["id"] for row in dup_body["groups"][0]["samples"]}
    assert group_ids == {ids["fpt"], duplicate_title_id}

    filtered = client.get("/api/admin/news?duplicates_only=true", headers=headers)
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 2

    detail = client.get(f"/api/admin/news/{ids['fpt']}", headers=headers).json()
    assert [peer["id"] for peer in detail["duplicates"]["by_title_published_date"]] == [
        duplicate_title_id
    ]

    # Không hỗ trợ xóa cứng tin tức.
    delete = client.delete(f"/api/admin/news/{ids['fpt']}", headers=headers)
    assert delete.status_code == 405
    db = factory()
    try:
        count = int(db.execute(text("SELECT COUNT(*) FROM news")).scalar() or 0)
        assert count == 5
    finally:
        db.close()
