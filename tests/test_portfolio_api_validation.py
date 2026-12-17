"""Kiểm thử validate API danh mục đầu tư (Phase 02C — Task 10).

Bao gồm dữ liệu biên: giá 0, số lượng âm, phí âm, loại giao dịch sai, mã rỗng,
``NaN``/``Infinity`` (trước Phase 02C gây 500), bán vượt số lượng (rollback),
và IDOR (không truy cập được danh mục người khác).
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.core.security import create_access_token


def _create_user(factory, username: str) -> int:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO users (username, email, password_hash, role, is_active) "
                "VALUES (:u, :e, 'x', 'user', 1)"
            ),
            {"u": username, "e": f"{username}@example.com"},
        )
        db.commit()
        return int(
            db.execute(
                text("SELECT id FROM users WHERE username = :u"), {"u": username}
            ).scalar()
        )
    finally:
        db.close()


def _create_portfolio(factory, user_id: int) -> int:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO investment_portfolios (user_id, name) "
                "VALUES (:u, 'P')"
            ),
            {"u": user_id},
        )
        db.commit()
        return int(
            db.execute(
                text("SELECT id FROM investment_portfolios WHERE user_id = :u"),
                {"u": user_id},
            ).scalar()
        )
    finally:
        db.close()


def _token(factory, user_id: int) -> str:
    from app.models.models import User

    db = factory()
    try:
        user = db.get(User, user_id)
        return create_access_token(user)
    finally:
        db.close()


@pytest.fixture()
def portfolio_client(api_client):
    client, factory = api_client
    user_id = _create_user(factory, "port_user")
    portfolio_id = _create_portfolio(factory, user_id)
    headers = {"Authorization": f"Bearer {_token(factory, user_id)}"}
    return client, factory, portfolio_id, headers


def _post(client, portfolio_id, headers, **payload):
    body = {"symbol": "AAA", "transaction_type": "BUY", "quantity": 100, "price": 10.0}
    body.update(payload)
    return client.post(
        f"/api/portfolio/{portfolio_id}/transactions", json=body, headers=headers
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"quantity": 0},
        {"quantity": -10},
        {"price": 0},
        {"price": -1},
        {"fee": -0.5},
        {"tax": -1},
        {"transaction_type": "HOLD"},
        {"symbol": ""},
        {"quantity": "NaN"},
        {"price": "Infinity"},
        {"quantity": "abc"},
    ],
)
def test_invalid_transaction_payload_returns_400(portfolio_client, payload):
    client, _factory, portfolio_id, headers = portfolio_client
    response = _post(client, portfolio_id, headers, **payload)
    assert response.status_code == 400, (payload, response.text)
    assert "detail" in response.json()
    assert "Traceback" not in response.text


def test_oversell_via_api_rolls_back(portfolio_client):
    client, factory, portfolio_id, headers = portfolio_client
    assert _post(client, portfolio_id, headers, quantity=10).status_code == 200

    response = _post(
        client, portfolio_id, headers, transaction_type="SELL", quantity=11
    )
    assert response.status_code == 400

    db = factory()
    try:
        count = db.execute(
            text("SELECT COUNT(*) FROM investment_transactions")
        ).scalar()
    finally:
        db.close()
    assert count == 1  # giao dịch bán không được lưu


def test_fee_is_calculated_from_portfolio_settings(portfolio_client):
    client, factory, portfolio_id, headers = portfolio_client
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO investment_fee_settings (portfolio_id, buy_fee_rate, "
                "sell_fee_rate, sell_tax_rate, custody_fee) "
                "VALUES (:p, 0.15, 0.15, 0.1, 0)"
            ),
            {"p": portfolio_id},
        )
        db.commit()
    finally:
        db.close()

    response = _post(client, portfolio_id, headers, quantity=100, price=10.0)
    assert response.status_code == 200

    db = factory()
    try:
        row = db.execute(
            text("SELECT fee, tax FROM investment_transactions")
        ).mappings().first()
    finally:
        db.close()
    assert float(row["fee"]) == pytest.approx(1.5)  # 1000 * 0.15%
    assert float(row["tax"]) == pytest.approx(0.0)  # BUY không có thuế


def test_cannot_access_other_users_portfolio(api_client):
    client, factory = api_client
    owner_id = _create_user(factory, "owner")
    other_id = _create_user(factory, "intruder")
    portfolio_id = _create_portfolio(factory, owner_id)
    headers = {"Authorization": f"Bearer {_token(factory, other_id)}"}

    response = client.get(
        f"/api/portfolio/{portfolio_id}/holdings", headers=headers
    )
    assert response.status_code == 404

    response = _post(client, portfolio_id, headers)
    assert response.status_code == 404
