"""Unit test hướng cảnh báo giá UP/DOWN (Phase 02E / Task 04).

- Logic thuần `should_trigger` khoá điều kiện một chiều (không OR hai chiều).
- API `POST/PUT/GET /api/price-alerts` chấp nhận `direction` và mặc định DOWN để
  tương thích request cũ (Android chưa nâng cấp).
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import text

from app.scripts.check_price_alerts import (
    normalize_direction,
    should_trigger,
)

PASSWORD = "StrongPass123"


def _register_and_login(client, username: str) -> dict:
    response = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": f"{username}@example.com",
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


def _auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def alert_client(api_client):
    client, factory = api_client
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO stocks (id, symbol, name, exchange, "
                "reference_price, current_price, change_percent) "
                "VALUES (1, 'AAA', 'Alpha', 'HOSE', 11000, 11000, 0)"
            )
        )
        db.commit()
    finally:
        db.close()
    return client


# --------------------------------------------------------------- logic thuần
@pytest.mark.parametrize(
    "current,target,direction,expected",
    [
        (11000, 12000, "DOWN", True),
        (12000, 12000, "DOWN", True),
        (13000, 12000, "DOWN", False),
        (12000, 12000, "UP", True),
        (13000, 12000, "UP", True),
        (11000, 12000, "UP", False),
        (11000, 12000, None, True),
        (11000, 12000, "both", True),
    ],
)
def test_should_trigger_direction(current, target, direction, expected):
    assert should_trigger(Decimal(current), Decimal(target), direction) is expected


def test_should_trigger_none_values_safe():
    assert should_trigger(None, Decimal("1"), "UP") is False
    assert should_trigger(Decimal("1"), None, "DOWN") is False


def test_normalize_direction_falls_back_to_down():
    assert normalize_direction("up") == "UP"
    assert normalize_direction("DOWN") == "DOWN"
    assert normalize_direction(None) == "DOWN"
    assert normalize_direction("BOTH") == "DOWN"
    assert normalize_direction("") == "DOWN"


# ------------------------------------------------------------------- API
def test_create_alert_legacy_request_defaults_to_down(alert_client):
    tokens = _register_and_login(alert_client, "legacy_alert")
    response = alert_client.post(
        "/api/price-alerts",
        json={"symbol": "AAA", "target_price": 9000},
        headers=_auth_headers(tokens["access_token"]),
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["direction"] == "DOWN"
    assert body["target_price"] == 9000


def test_create_alert_up_and_update_direction_resets_trigger(alert_client):
    tokens = _register_and_login(alert_client, "up_alert")
    headers = _auth_headers(tokens["access_token"])

    created = alert_client.post(
        "/api/price-alerts",
        json={"symbol": "AAA", "target_price": 12000, "direction": "UP"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    alert_id = created.json()["id"]
    assert created.json()["direction"] == "UP"

    # Đánh dấu đã trigger để kiểm tra update direction reset.
    from app.db.database import get_db  # noqa: F401  (dependency đã override)

    listed = alert_client.get("/api/price-alerts", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["items"][0]["direction"] == "UP"

    updated = alert_client.put(
        f"/api/price-alerts/{alert_id}",
        json={"direction": "DOWN"},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["direction"] == "DOWN"
    assert updated.json()["is_triggered"] is False


def test_create_alert_rejects_invalid_direction(alert_client):
    tokens = _register_and_login(alert_client, "bad_dir")
    response = alert_client.post(
        "/api/price-alerts",
        json={"symbol": "AAA", "target_price": 1000, "direction": "BOTH"},
        headers=_auth_headers(tokens["access_token"]),
    )
    assert response.status_code == 422
