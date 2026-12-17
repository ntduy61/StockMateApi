"""Phân trang lịch sử giao dịch có running balance (Phase 02D / Task 06).

Không thể dùng LIMIT/OFFSET thuần vì giá vốn bình quân cần toàn bộ giao dịch
trước đó. Test chứng minh:
- Trang trả đúng thứ tự mới nhất trước, đúng offset/limit.
- Tổng và thống kê tính trên TOÀN BỘ giao dịch đã lọc (không chỉ trang hiện tại).
- Dữ liệu lớn (250 dòng) vẫn chính xác.
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

from sqlalchemy import text

from app.core.security import create_access_token


def _setup(api_client, count: int = 250):
    client, factory = api_client
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO users (username, email, password_hash, role, is_active) "
                "VALUES ('page_user', 'page@example.com', 'x', 'user', 1)"
            )
        )
        db.commit()
        user_id = int(
            db.execute(
                text("SELECT id FROM users WHERE username = 'page_user'")
            ).scalar()
        )
        db.execute(
            text(
                "INSERT INTO investment_portfolios (user_id, name) "
                "VALUES (:u, 'P')"
            ),
            {"u": user_id},
        )
        db.commit()
        portfolio_id = int(
            db.execute(
                text(
                    "SELECT id FROM investment_portfolios WHERE user_id = :u"
                ),
                {"u": user_id},
            ).scalar()
        )
        start = date(2025, 1, 1)
        for index in range(count):
            db.execute(
                text(
                    "INSERT INTO investment_transactions "
                    "(portfolio_id, symbol, transaction_type, quantity, price, "
                    "fee, tax, transaction_date) "
                    "VALUES (:p, 'AAA', 'BUY', 10, 10000, 100, 0, :d)"
                ),
                {
                    "p": portfolio_id,
                    "d": (start + timedelta(days=index)).isoformat(),
                },
            )
        db.commit()
        user = db.execute(
            text("SELECT * FROM users WHERE id = :u"), {"u": user_id}
        ).mappings().first()
        token = create_access_token(SimpleNamespace(**dict(user)))
    finally:
        db.close()
    return client, portfolio_id, {"Authorization": f"Bearer {token}"}


def test_transactions_pagination_and_statistics(api_client):
    client, portfolio_id, headers = _setup(api_client)

    response = client.get(
        f"/api/portfolio/{portfolio_id}/transactions?limit=10&offset=25",
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["total"] == 250
    assert len(body["data"]) == 10
    # Mới nhất trước: id 250..241; offset 25 ⇒ id 225..216.
    assert [item["id"] for item in body["data"]] == list(range(225, 215, -1))
    assert body["statistics"]["total_transactions"] == 250
    assert body["statistics"]["total_fee"] == 250 * 100
    assert body["statistics"]["realized_profit"] == 0


def test_transactions_filter_and_offset_validation(api_client):
    client, portfolio_id, headers = _setup(api_client, count=30)

    response = client.get(
        f"/api/portfolio/{portfolio_id}/transactions?limit=5&offset=0&type=SELL",
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["total"] == 0
    assert response.json()["data"] == []

    too_large = client.get(
        f"/api/portfolio/{portfolio_id}/transactions?offset=20000",
        headers=headers,
    )
    assert too_large.status_code == 422
