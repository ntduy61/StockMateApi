"""Bảo mật ADMIN04 / TASK 06 — kiểm tra tĩnh + phân quyền toàn bộ API mới.

Bao gồm:
- Ma trận phân quyền: **mọi** endpoint quản trị mới đều 401 (anonymous) và 403
  (user thường), kể cả ``POST /api/admin/notifications/broadcast`` (đã chuyển
  sang ``require_admin``).
- Quét mã nguồn: mọi route trong ``admin_content.py`` dùng ``Depends(require_admin)``;
  lớp tin tức **không** gọi hàm gửi thông báo; không lộ push token trong các
  service giám sát; không còn ``check_admin_permission`` viết tay; không có
  route DELETE cho tin tức / danh mục tin.
"""

from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import select

from app.core.security import create_access_token, password_hash
from app.models.models import User
from app.services.admin_audit import AUDIT_ACTIONS
from app.services.session_service import create_session

API_ROOT = Path(__file__).resolve().parents[1]
PWD = "UserSecret123!"

NEW_ADMIN_ENDPOINTS = [
    ("get", "/api/admin/news", {}),
    ("get", "/api/admin/news/facets", {}),
    ("get", "/api/admin/news/duplicates", {}),
    ("get", "/api/admin/news/1", {}),
    ("patch", "/api/admin/news/1", {"json": {"title": "Hacked"}}),
    ("get", "/api/admin/news-categories", {}),
    ("post", "/api/admin/news-categories", {"json": {"name": "Hacked"}}),
    ("patch", "/api/admin/news-categories/1", {"json": {"name": "Hacked"}}),
    ("get", "/api/admin/documents", {}),
    ("get", "/api/admin/documents/summary", {}),
    ("get", "/api/admin/documents/link-check", {}),
    ("get", "/api/admin/price-alerts/summary", {}),
    ("get", "/api/admin/price-alerts", {}),
    ("get", "/api/admin/price-alerts/1", {}),
    ("get", "/api/admin/notifications/summary", {}),
    ("get", "/api/admin/notifications", {}),
    ("get", "/api/admin/notifications/1", {}),
    (
        "post",
        "/api/admin/notifications/broadcast",
        {"json": {"title": "T", "message": "M"}},
    ),
]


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


def test_all_admin04_endpoints_reject_anonymous(api_client):
    client, factory = api_client
    _insert_user(factory, "adm04_anon", role="admin")
    for method, path, kwargs in NEW_ADMIN_ENDPOINTS:
        response = getattr(client, method)(path, **kwargs)
        assert (
            response.status_code == 401
        ), f"{method.upper()} {path}: {response.status_code}"


def test_all_admin04_endpoints_forbid_normal_user(api_client):
    client, factory = api_client
    _insert_user(factory, "plain04_user", role="user")
    headers = {"Authorization": f"Bearer {_token_for(factory, 'plain04_user')}"}
    for method, path, kwargs in NEW_ADMIN_ENDPOINTS:
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert (
            response.status_code == 403
        ), f"{method.upper()} {path}: {response.status_code}"
        assert "items" not in response.text
        assert "expo_push_token" not in response.text


def test_every_route_in_admin_content_requires_require_admin():
    source = (API_ROOT / "app/api/v1/endpoints/admin_content.py").read_text(
        encoding="utf-8"
    )
    route_blocks = re.findall(
        r"@router\.(get|post|patch|delete|put)\(([^)]*)\)\s*\n(.*?)(?=\n@router\.|\Z)",
        source,
        flags=re.DOTALL,
    )
    assert len(route_blocks) == 17, f"số route lạ: {len(route_blocks)}"
    for method, path, body in route_blocks:
        assert "Depends(require_admin)" in body, f"{method} {path} thiếu require_admin"
        assert method != "delete", f"Không được có endpoint DELETE ({path})"


def test_news_layer_never_sends_notifications():
    for name in (
        "app/services/admin_news.py",
        "app/services/admin_news_categories.py",
        "app/services/news_ingest.py",
    ):
        source = (API_ROOT / name).read_text(encoding="utf-8")
        assert "send_push_result(" not in source, name
        assert "send_expo_push(" not in source, name
        if name.endswith("news_ingest.py"):
            # Lớp lưu trữ chỉ gọi thông báo trong ``notify_new_news`` (tách riêng).
            assert "def notify_new_news" in source
        else:
            assert "send_news_notification(" not in source, name


def test_admin_services_never_select_push_tokens():
    for name in (
        "app/services/admin_notifications.py",
        "app/services/admin_alerts.py",
        "app/services/admin_news.py",
        "app/services/admin_documents.py",
    ):
        source = (API_ROOT / name).read_text(encoding="utf-8")
        # Bỏ docstring (chỉ giải thích nguyên tắc) rồi mới quét mã thực thi.
        code = re.sub(r'""".*?"""', "", source, flags=re.DOTALL)
        assert "expo_push_token" not in code, name
        # Không trả push_ticket_id ra API (chỉ đọc để tính cờ has_ticket).
        assert '"push_ticket_id":' not in code, name


def test_rbac_helpers_are_normalised_and_audit_actions_registered():
    notifications_source = (
        API_ROOT / "app/api/v1/endpoints/notifications.py"
    ).read_text(encoding="utf-8")
    notifications_code = re.sub(
        r'""".*?"""', "", notifications_source, flags=re.DOTALL
    )
    assert "def check_admin_permission" not in notifications_code
    assert "check_admin_permission(" not in notifications_code
    assert "Depends(require_admin)" in notifications_code

    for action in (
        "news.update",
        "news_category.create",
        "news_category.update",
        "notification.broadcast",
    ):
        assert action in AUDIT_ACTIONS, action
