"""Kiểm thử xoá tài khoản trên MariaDB thật (Phase 02C — Task 06).

Kịch bản:
1. Hai tài khoản độc lập A/B với đầy đủ dữ liệu cá nhân (watchlist, portfolio,
   giao dịch, fee settings, cảnh báo giá, thông báo, push device, session,
   news push logs, alert logs).
2. Xoá A ⇒ toàn bộ dữ liệu A = 0, users A mất; dữ liệu B **không đổi**;
   dữ liệu cổ phiếu dùng chung không đổi.
3. Failure injection: thêm ràng buộc FK RESTRICT (bảng ``user_audit_locks`` chỉ có
   trong schema test) ⇒ xoá thất bại và **rollback toàn bộ**.
4. Qua API: sai mật khẩu ⇒ 400 (tài khoản còn), đúng ⇒ 200, token A hết hiệu lực.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.core.security import password_hash
from app.models.models import User
from app.services.account_deletion import delete_user_account

pytestmark = pytest.mark.mariadb

PERSONAL_TABLES = (
    "watchlists",
    "investment_portfolios",
    "investment_transactions",
    "investment_fee_settings",
    "price_alerts",
    "notifications",
    "notification_settings",
    "push_devices",
    "news_push_logs",
    "watchlist_price_alert_logs",
    "user_sessions",
)


def _stock_ids(engine) -> dict[str, int]:
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT symbol, id FROM stocks")).all()
    return {symbol: stock_id for symbol, stock_id in rows}


def _seed_profile(engine, user_id: int, stock_id: int, suffix: str) -> None:
    """Tạo dữ liệu cá nhân đầy đủ cho 1 user."""
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO watchlists (user_id, stock_id, note) VALUES (:u, :s, :n)"),
            {"u": user_id, "s": stock_id, "n": f"note-{suffix}"},
        )
        conn.execute(
            text("INSERT INTO notification_settings (user_id) VALUES (:u)"),
            {"u": user_id},
        )
        conn.execute(
            text(
                "INSERT INTO investment_portfolios (user_id, name, description) "
                "VALUES (:u, :name, :desc)"
            ),
            {"u": user_id, "name": f"Portfolio {suffix}", "desc": "test"},
        )
        portfolio_id = conn.execute(
            text("SELECT id FROM investment_portfolios WHERE user_id = :u"),
            {"u": user_id},
        ).scalar()
        conn.execute(
            text(
                "INSERT INTO investment_fee_settings (portfolio_id, buy_fee_rate, "
                "sell_fee_rate, sell_tax_rate, custody_fee) "
                "VALUES (:p, 0.15, 0.15, 0.1, 0)"
            ),
            {"p": portfolio_id},
        )
        conn.execute(
            text(
                "INSERT INTO investment_transactions (portfolio_id, symbol, "
                "transaction_type, quantity, price, fee, tax, transaction_date) "
                "VALUES (:p, 'AAA', 'BUY', 100, 10.5, 1.575, 0, '2026-01-02 09:00:00')"
            ),
            {"p": portfolio_id},
        )
        conn.execute(
            text(
                "INSERT INTO price_alerts (user_id, symbol, target_price) "
                "VALUES (:u, 'AAA', 12.5)"
            ),
            {"u": user_id},
        )
        conn.execute(
            text(
                "INSERT INTO notifications (user_id, symbol, notification_type, "
                "title, message) VALUES (:u, 'AAA', 'price', 'Title', 'Body')"
            ),
            {"u": user_id},
        )
        conn.execute(
            text(
                "INSERT INTO push_devices (user_id, expo_push_token, platform, "
                "device_name, is_active) VALUES (:u, :token, 'android', 'dev', 1)"
            ),
            {"u": user_id, "token": f"ExponentPushToken[test-{suffix}]"},
        )
        conn.execute(
            text("INSERT INTO news_push_logs (user_id, news_id) VALUES (:u, 1)"),
            {"u": user_id},
        )
        conn.execute(
            text(
                "INSERT INTO watchlist_price_alert_logs (user_id, stock_id, symbol, "
                "direction) VALUES (:u, :s, 'AAA', 'up')"
            ),
            {"u": user_id, "s": stock_id},
        )
        for index in range(2):  # 2 phiên (2 thiết bị)
            conn.execute(
                text(
                    "INSERT INTO user_sessions (user_id, refresh_token_hash, "
                    "token_family_id, expires_at) "
                    "VALUES (:u, :h, :f, DATE_ADD(NOW(), INTERVAL 30 DAY))"
                ),
                {"u": user_id, "h": f"hash-{suffix}-{index}", "f": f"family-{suffix}"},
            )


def _count_for_user(engine, user_id: int) -> dict[str, int]:
    counts: dict[str, int] = {}
    with engine.connect() as conn:
        for table in PERSONAL_TABLES:
            if table in ("investment_transactions", "investment_fee_settings"):
                value = conn.execute(
                    text(
                        f"SELECT COUNT(*) FROM {table} t "
                        "JOIN investment_portfolios p ON p.id = t.portfolio_id "
                        "WHERE p.user_id = :u"
                    ),
                    {"u": user_id},
                ).scalar()
            else:
                value = conn.execute(
                    text(f"SELECT COUNT(*) FROM {table} WHERE user_id = :u"),
                    {"u": user_id},
                ).scalar()
            counts[table] = int(value or 0)
    return counts


def _create_user(engine, username: str) -> int:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (username, email, password_hash, role, is_active) "
                "VALUES (:name, :email, :pw, 'user', 1)"
            ),
            {
                "name": username,
                "email": f"{username}@example.test",
                "pw": password_hash.hash("Passw0rd!123"),
            },
        )
        return int(
            conn.execute(
                text("SELECT id FROM users WHERE username = :name"), {"name": username}
            ).scalar()
        )


@pytest.fixture()
def two_users(seed_stocks, maria_engine):
    stock_ids = _stock_ids(maria_engine)
    user_a = _create_user(maria_engine, "alice")
    user_b = _create_user(maria_engine, "bob")
    _seed_profile(maria_engine, user_a, stock_ids["AAA"], "a")
    _seed_profile(maria_engine, user_b, stock_ids["BBB"], "b")
    return {
        "engine": maria_engine,
        "a": user_a,
        "b": user_b,
        "stocks": stock_ids,
    }


def test_delete_account_removes_only_own_data(two_users, maria_session_factory):
    engine = two_users["engine"]
    user_a = two_users["a"]
    user_b = two_users["b"]

    before_a = _count_for_user(engine, user_a)
    before_b = _count_for_user(engine, user_b)
    assert all(count > 0 for count in before_a.values()), before_a
    assert all(count > 0 for count in before_b.values()), before_b

    db = maria_session_factory()
    try:
        user = db.get(User, user_a)
        counts = delete_user_account(db, user)
        assert counts["users"] == 1
        assert counts["user_sessions"] == 2
        assert counts["investment_transactions"] == 1
    finally:
        db.close()

    after_a = _count_for_user(engine, user_a)
    after_b = _count_for_user(engine, user_b)

    assert all(value == 0 for value in after_a.values()), after_a
    assert after_b == before_b

    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT COUNT(*) FROM users WHERE id = :u"), {"u": user_a}
        ).scalar() == 0
        assert conn.execute(
            text("SELECT COUNT(*) FROM users WHERE id = :u"), {"u": user_b}
        ).scalar() == 1
        # Dữ liệu thị trường dùng chung không bị đụng.
        assert conn.execute(text("SELECT COUNT(*) FROM stocks")).scalar() == 3
        assert conn.execute(text("SELECT COUNT(*) FROM stock_prices")).scalar() == 0


def test_delete_account_rolls_back_entirely_on_fk_failure(two_users, maria_session_factory):
    """FK RESTRICT (bảng test) làm bước xoá users thất bại ⇒ rollback toàn bộ."""
    engine = two_users["engine"]
    user_a = two_users["a"]

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_audit_locks (user_id, reason) "
                "VALUES (:u, 'failure-injection')"
            ),
            {"u": user_a},
        )

    before = _count_for_user(engine, user_a)
    db = maria_session_factory()
    try:
        user = db.get(User, user_a)
        with pytest.raises(Exception):
            delete_user_account(db, user)
    finally:
        db.close()

    after = _count_for_user(engine, user_a)
    assert after == before, f"Rollback không hoàn tất: {after} != {before}"
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT COUNT(*) FROM users WHERE id = :u"), {"u": user_a}
        ).scalar() == 1


def test_delete_account_via_api_invalidates_tokens(
    api_client_maria, seed_stocks, maria_session_factory
):
    client, factory = api_client_maria
    username = "carol"
    password = "Passw0rd!123"

    register = client.post(
        "/api/auth/register",
        json={
            "username": username,
            "email": "carol@example.com",
            "password": password,
            "full_name": "Carol",
        },
    )
    assert register.status_code == 201, register.text

    login = client.post(
        "/api/auth/login", data={"username": username, "password": password}
    )
    assert login.status_code == 200, login.text
    access_token = login.json()["access_token"]
    refresh_token = login.json()["refresh_token"]
    headers = {"Authorization": f"Bearer {access_token}"}

    # Sai mật khẩu ⇒ 400, tài khoản vẫn còn.
    wrong = client.request(
        "DELETE", "/api/auth/me", headers=headers, json={"password": "sai-mat-khau"}
    )
    assert wrong.status_code == 400
    assert client.get("/api/auth/me", headers=headers).status_code == 200

    # Đúng mật khẩu ⇒ 200, dữ liệu sạch, token cũ mất hiệu lực.
    ok = client.request(
        "DELETE", "/api/auth/me", headers=headers, json={"password": password}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["deleted"]["users"] == 1

    assert client.get("/api/auth/me", headers=headers).status_code == 401
    refreshed = client.post("/api/auth/refresh", json={"refresh_token": refresh_token})
    assert refreshed.status_code == 401

    db = factory()
    try:
        remaining = db.execute(
            text("SELECT COUNT(*) FROM users WHERE username = :n"), {"n": username}
        ).scalar()
        assert remaining == 0
    finally:
        db.close()
