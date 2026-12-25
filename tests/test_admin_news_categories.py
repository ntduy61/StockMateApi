"""Quản lý danh mục tin — ADMIN04 / TASK 02 (offline SQLite in-memory).

Kiểm tra: phân quyền backend, danh sách kèm số tin, tạo mới (slug tự sinh +
chống trùng + audit), sửa + bật/tắt ``is_active`` (mềm), không xóa cứng.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select, text

from app.core.security import create_access_token, password_hash
from app.models.models import AdminAuditLog, User
from app.services.admin_news_categories import slugify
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
            db,
            user,
            device_name="Test Device",
            user_agent="pytest",
            ip_address="127.0.0.1",
        )
        return create_access_token(user, session_id=int(session.id))
    finally:
        db.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _audit_rows(factory) -> list[AdminAuditLog]:
    db = factory()
    try:
        return list(db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id)).all())
    finally:
        db.close()


def test_slugify_handles_vietnamese():
    assert slugify("Trả cổ tức & Chốt quyền") == "tra-co-tuc-chot-quyen"
    assert slugify("Tăng vốn - Cổ phiếu quỹ") == "tang-von-co-phieu-quy"
    assert slugify("Đại hội cổ đông") == "dai-hoi-co-dong"
    assert slugify("   ") == ""


CATEGORY_ENDPOINTS = [
    ("get", "/api/admin/news-categories", {}),
    ("post", "/api/admin/news-categories", {"json": {"name": "Mới"}}),
    ("patch", "/api/admin/news-categories/1", {"json": {"name": "Đổi"}}),
]


def test_admin_news_category_endpoints_require_admin(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_cat_anon", role="admin")
    for method, path, kwargs in CATEGORY_ENDPOINTS:
        assert getattr(client, method)(path, **kwargs).status_code == 401

    _insert_user(factory, "plain_cat_user", role="user")
    headers = _auth(_token_for(factory, "plain_cat_user"))
    for method, path, kwargs in CATEGORY_ENDPOINTS:
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 403, f"{method.upper()} {path}"


def test_admin_news_categories_list_create_update_and_no_delete(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_cat", role="admin")
    headers = _auth(_token_for(factory, "adm_cat"))

    created = client.post(
        "/api/admin/news-categories",
        json={"name": "Trả cổ tức", "description": "Tin trả cổ tức"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["changed"] is True
    assert body["action"] == "news_category.create"
    category = body["category"]
    assert category["slug"] == "tra-co-tuc"
    assert category["is_active"] is True
    assert category["news_count"] == 0
    category_id = category["id"]

    # Trùng slug ⇒ 409.
    duplicate = client.post(
        "/api/admin/news-categories",
        json={"name": "Trả cổ tức khác", "slug": "tra-co-tuc"},
        headers=headers,
    )
    assert duplicate.status_code == 409

    invalid_slug = client.post(
        "/api/admin/news-categories",
        json={"name": "X", "slug": "Sai Slug!"},
        headers=headers,
    )
    assert invalid_slug.status_code == 400

    empty_name = client.post(
        "/api/admin/news-categories", json={"name": "   "}, headers=headers
    )
    assert empty_name.status_code in (400, 422)

    # Gắn 1 tin vào danh mục ⇒ danh sách đếm đúng số tin.
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO news (category_id, stock_symbol, title, source, "
                "source_url, published_at, created_at, updated_at) VALUES "
                "(:category_id, 'FPT', 'Tin FPT', 'CafeF', 'https://cafef.vn/a.chn', "
                ":now, :now, :now)"
            ),
            {"category_id": category_id, "now": _utcnow()},
        )
        db.commit()
    finally:
        db.close()

    listing = client.get("/api/admin/news-categories", headers=headers)
    assert listing.status_code == 200, listing.text
    list_body = listing.json()
    assert list_body["total"] == 1
    assert list_body["active"] == 1
    assert list_body["items"][0]["news_count"] == 1

    # Sửa tên + tắt hiển thị (mềm).
    updated = client.patch(
        f"/api/admin/news-categories/{category_id}",
        json={"name": "Trả cổ tức (mới)", "is_active": False},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    update_body = updated.json()
    assert update_body["changed"] is True
    assert sorted(update_body["changed_fields"]) == ["is_active", "name"]
    assert update_body["category"]["is_active"] is False
    assert update_body["category"]["name"] == "Trả cổ tức (mới)"

    # Idempotent: gửi lại đúng dữ liệu ⇒ changed=False, không ghi thêm audit.
    same = client.patch(
        f"/api/admin/news-categories/{category_id}",
        json={"name": "Trả cổ tức (mới)"},
        headers=headers,
    )
    assert same.status_code == 200
    assert same.json()["changed"] is False

    inactive_only = client.get(
        "/api/admin/news-categories?include_inactive=false", headers=headers
    )
    assert inactive_only.json()["total"] == 0

    missing = client.patch(
        "/api/admin/news-categories/999999",
        json={"name": "Không tồn tại"},
        headers=headers,
    )
    assert missing.status_code == 404

    # Không hỗ trợ xóa cứng danh mục.
    delete = client.delete(
        f"/api/admin/news-categories/{category_id}", headers=headers
    )
    assert delete.status_code == 405

    rows = _audit_rows(factory)
    assert [row.action for row in rows] == [
        "news_category.create",
        "news_category.update",
    ]
    assert rows[0].target_username == "category:tra-co-tuc"
    assert rows[1].admin_username == "adm_cat"

    db = factory()
    try:
        count = int(
            db.execute(text("SELECT COUNT(*) FROM news_categories")).scalar() or 0
        )
        assert count == 1
    finally:
        db.close()
