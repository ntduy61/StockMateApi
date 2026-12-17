"""Smoke test API trên MariaDB thật — phần 1 (Phase 02C — Task 08/12).

- ``GET /api/stocks``: COUNT + phân trang + lọc trên schema thật.
- Notifications: phân trang + đếm chưa đọc (raw SQL).
- Lỗi 404/422 có ``X-Request-ID`` và không lộ chi tiết nội bộ.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.mariadb

PASSWORD = "Passw0rd!123"


def _register_and_login(client, username: str, email: str) -> dict:
    response = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": email,
            "password": PASSWORD,
            "full_name": username.title(),
        },
    )
    assert response.status_code == 201, response.text
    response = client.post(
        "/api/auth/login", data={"username": username, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_stocks_list_count_and_pagination(api_client_maria, seed_stocks):
    client, _factory = api_client_maria

    response = client.get("/api/stocks", params={"q": "AA"})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert [item["symbol"] for item in body["items"]] == ["AAA"]

    response = client.get("/api/stocks", params={"page": 1, "page_size": 2})
    body = response.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2

    assert client.get("/api/stocks", params={"page_size": 101}).status_code == 422


def test_notifications_pagination_on_mariadb(api_client_maria, seed_stocks):
    client, factory = api_client_maria
    tokens = _register_and_login(client, "notif_user", "notif@example.com")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    me = client.get("/api/auth/me", headers=headers).json()
    db = factory()
    try:
        for index in range(5):
            db.execute(
                text(
                    "INSERT INTO notifications (user_id, symbol, notification_type, "
                    "title, message) VALUES (:u, 'AAA', 'price', :t, 'body')"
                ),
                {"u": me["id"], "t": f"Tin {index}"},
            )
        db.commit()
    finally:
        db.close()

    response = client.get(
        "/api/notifications", params={"page": 1, "page_size": 2}, headers=headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 5
    assert len(body["items"]) == 2

    unread = client.get("/api/notifications/unread-count", headers=headers)
    assert unread.status_code == 200
    assert unread.json()["unread_count"] == 5


def test_error_responses_have_request_id_and_no_internal_details(
    api_client_maria, seed_stocks
):
    client, _factory = api_client_maria

    response = client.get("/api/stocks/ZZZ")
    assert response.status_code == 404
    assert response.headers.get("X-Request-ID")
    assert "Traceback" not in response.text

    response = client.get("/api/stocks", params={"page_size": 0})
    assert response.status_code == 422
    assert response.headers.get("X-Request-ID")
    assert "sql" not in response.text.lower()
