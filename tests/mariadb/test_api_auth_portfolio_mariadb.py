"""Smoke test auth/watchlist trên MariaDB thật (Phase 02C — Task 05/08/10).

- Auth flow thật: register → login → me → refresh (rotate) → reuse ⇒ thu hồi phiên.
- Logout idempotent + thu hồi phiên.
- Watchlist CRUD + IDOR 2 user.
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


def test_auth_flow_on_mariadb(api_client_maria, seed_stocks):
    client, factory = api_client_maria
    tokens = _register_and_login(client, "maria_user", "maria@example.com")

    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["username"] == "maria_user"

    refreshed = client.post(
        "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 200
    new_tokens = refreshed.json()
    assert new_tokens["refresh_token"] != tokens["refresh_token"]

    # Token cũ đã rotate ⇒ dùng lại bị coi là reuse và thu hồi phiên.
    reused = client.post(
        "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert reused.status_code == 401

    # Phiên đã bị thu hồi ⇒ access token mới cũng không dùng được.
    headers_new = {"Authorization": f"Bearer {new_tokens['access_token']}"}
    assert client.get("/api/auth/me", headers=headers_new).status_code == 401

    db = factory()
    try:
        row = db.execute(
            text(
                "SELECT revoked_reason FROM user_sessions s "
                "JOIN users u ON u.id = s.user_id WHERE u.username = 'maria_user'"
            )
        ).mappings().first()
        assert row["revoked_reason"] == "reuse_detected"
    finally:
        db.close()


def test_logout_revokes_session(api_client_maria, seed_stocks):
    client, _factory = api_client_maria
    tokens = _register_and_login(client, "logout_user", "logout@example.com")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    assert client.get("/api/auth/me", headers=headers).status_code == 200
    response = client.post(
        "/api/auth/logout",
        headers=headers,
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert response.status_code == 200
    assert response.json()["revoked"] is True

    again = client.post(
        "/api/auth/logout",
        headers=headers,
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert again.status_code == 200
    assert client.get("/api/auth/me", headers=headers).status_code == 401
    assert (
        client.post(
            "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
        ).status_code
        == 401
    )


def test_watchlist_and_idor_on_mariadb(api_client_maria, seed_stocks):
    client, _factory = api_client_maria
    alice = _register_and_login(client, "wl_alice", "wl_alice@example.com")
    bob = _register_and_login(client, "wl_bob", "wl_bob@example.com")

    alice_headers = {"Authorization": f"Bearer {alice['access_token']}"}
    bob_headers = {"Authorization": f"Bearer {bob['access_token']}"}

    created = client.post(
        "/api/watchlist",
        json={"symbol": "AAA", "note": "theo dõi"},
        headers=alice_headers,
    )
    assert created.status_code == 201, created.text
    watchlist_id = created.json()["data"]["id"]
    assert watchlist_id

    duplicate = client.post(
        "/api/watchlist", json={"symbol": "AAA"}, headers=alice_headers
    )
    assert duplicate.status_code == 409

    bob_list = client.get("/api/watchlist", headers=bob_headers)
    assert bob_list.status_code == 200
    assert bob_list.json()["items"] == []

    bob_delete = client.delete(f"/api/watchlist/{watchlist_id}", headers=bob_headers)
    assert bob_delete.status_code in (403, 404)

    assert (
        client.delete(f"/api/watchlist/{watchlist_id}", headers=alice_headers).status_code
        == 200
    )


def test_portfolio_flow_on_mariadb(api_client_maria, seed_stocks):
    client, _factory = api_client_maria
    tokens = _register_and_login(client, "pf_user", "pf@example.com")
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    created = client.post(
        "/api/portfolio/", json={"name": "Danh mục test"}, headers=headers
    )
    assert created.status_code in (200, 201), created.text
    body = created.json()
    portfolio_id = body.get("id") or body.get("data", {}).get("id")
    assert portfolio_id, body

    for quantity, price in ((100, 10000.0), (50, 12000.0)):
        response = client.post(
            f"/api/portfolio/{portfolio_id}/transactions",
            json={
                "symbol": "AAA",
                "transaction_type": "BUY",
                "quantity": quantity,
                "price": price,
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text

    holdings = client.get(f"/api/portfolio/{portfolio_id}/holdings", headers=headers)
    assert holdings.status_code == 200
    data = holdings.json()["data"]
    assert len(data) == 1
    holding = data[0]
    assert holding["quantity"] == pytest.approx(150.0)
    assert holding["cost_value"] == pytest.approx(1600000.0)
    assert holding["average_cost"] == pytest.approx(10666.666667, rel=1e-6)

