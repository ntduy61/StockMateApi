"""Integration test portfolio nâng cao trên MariaDB (Phase 02E / Task 11).

Bổ sung các trường hợp Phase 02D chưa kiểm thử:
- Update transaction không được tạo số lượng âm / bán vượt holdings.
- Delete BUY khi còn SELL phía sau ⇒ rollback (không làm sai lịch sử holdings).
- Realized P/L khi bán hết, mua lại sau khi bán hết.
- Giao dịch backdated làm thay đổi giá vốn bình quân (phương pháp KHÔNG đổi).
- Fee settings áp dụng cho giao dịch mới.
- Concurrent update/delete cùng transaction ⇒ không âm, không crash 500.

Không thay đổi phương pháp giá vốn bình quân. Không gửi request production.
"""

from __future__ import annotations

import threading

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.api.v1.endpoints.portfolio import (
    calculate_portfolio,
    create_transaction,
    delete_transaction,
    update_portfolio_fee_settings,
    update_transaction,
)
from app.models.models import User

pytestmark = pytest.mark.mariadb


def _make_portfolio(engine, factory, username: str):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash, is_active) "
            "VALUES (%s, %s, 'x', 1)",
            (username, f"{username}@example.com"),
        )
        user_id = int(
            conn.exec_driver_sql(
                "SELECT id FROM users WHERE username=%s", (username,)
            ).scalar()
        )
        conn.exec_driver_sql(
            "INSERT INTO investment_portfolios (user_id, name) VALUES (%s, 'P')",
            (user_id,),
        )
        portfolio_id = int(
            conn.exec_driver_sql(
                "SELECT id FROM investment_portfolios WHERE user_id=%s", (user_id,)
            ).scalar()
        )
        conn.exec_driver_sql(
            "INSERT INTO investment_fee_settings (portfolio_id) VALUES (%s)",
            (portfolio_id,),
        )
    return user_id, portfolio_id


def _buy(factory, user_id, portfolio_id, *, quantity, price, day):
    db = factory()
    try:
        user = db.get(User, user_id)
        return create_transaction(
            portfolio_id,
            {
                "symbol": "AAA",
                "transaction_type": "BUY",
                "quantity": quantity,
                "price": price,
                "transaction_date": day,
            },
            db,
            user,
        )
    finally:
        db.close()


def _sell(factory, user_id, portfolio_id, *, quantity, price, day):
    db = factory()
    try:
        user = db.get(User, user_id)
        return create_transaction(
            portfolio_id,
            {
                "symbol": "AAA",
                "transaction_type": "SELL",
                "quantity": quantity,
                "price": price,
                "transaction_date": day,
            },
            db,
            user,
        )
    finally:
        db.close()


def _transaction_ids(engine, portfolio_id):
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT id, transaction_type FROM investment_transactions "
            "WHERE portfolio_id=%s ORDER BY id",
            (portfolio_id,),
        ).fetchall()
    return rows


def _snapshot(factory, portfolio_id):
    db = factory()
    try:
        return calculate_portfolio(db, portfolio_id)
    finally:
        db.close()


def test_update_transaction_cannot_create_negative_or_oversell(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    user_id, portfolio_id = _make_portfolio(
        maria_engine, maria_session_factory, "neg_update"
    )
    _buy(maria_session_factory, user_id, portfolio_id, quantity=100, price=10000, day="2026-01-01")
    buy_id, _ = _transaction_ids(maria_engine, portfolio_id)[0]

    db = maria_session_factory()
    try:
        user = db.get(User, user_id)
        # Số lượng âm bị chặn ngay ở validate.
        with pytest.raises(HTTPException) as negative:
            update_transaction(
                portfolio_id, buy_id, {"quantity": -50}, db, user
            )
        assert negative.value.status_code in (400, 422)

        # Đổi BUY thành SELL 150 khi chỉ có 100 ⇒ calculate_portfolio chặn.
        with pytest.raises(HTTPException) as oversell:
            update_transaction(
                portfolio_id,
                buy_id,
                {"transaction_type": "SELL", "quantity": 150},
                db,
                user,
            )
        assert oversell.value.status_code == 400
    finally:
        db.rollback()
        db.close()

    snapshot = _snapshot(maria_session_factory, portfolio_id)
    assert snapshot["holdings"][0]["quantity"] == 100
    assert snapshot["summary"]["total_quantity"] == 100


def test_delete_buy_with_later_sell_is_rejected_and_rolls_back(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    user_id, portfolio_id = _make_portfolio(
        maria_engine, maria_session_factory, "del_guard"
    )
    _buy(maria_session_factory, user_id, portfolio_id, quantity=100, price=10000, day="2026-01-01")
    _sell(maria_session_factory, user_id, portfolio_id, quantity=40, price=12000, day="2026-01-02")
    buy_id = _transaction_ids(maria_engine, portfolio_id)[0][0]

    db = maria_session_factory()
    try:
        user = db.get(User, user_id)
        with pytest.raises(HTTPException) as blocked:
            delete_transaction(portfolio_id, buy_id, db, user)
        assert blocked.value.status_code == 400
    finally:
        db.rollback()
        db.close()

    rows = _transaction_ids(maria_engine, portfolio_id)
    assert len(rows) == 2, "Rollback phải giữ nguyên lịch sử giao dịch"
    snapshot = _snapshot(maria_session_factory, portfolio_id)
    assert snapshot["holdings"][0]["quantity"] == 60


def test_realized_profit_full_sell_then_buy_again(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    user_id, portfolio_id = _make_portfolio(
        maria_engine, maria_session_factory, "realized"
    )
    _buy(maria_session_factory, user_id, portfolio_id, quantity=100, price=10000, day="2026-01-01")
    _sell(maria_session_factory, user_id, portfolio_id, quantity=100, price=12000, day="2026-01-02")

    snapshot = _snapshot(maria_session_factory, portfolio_id)
    # (12000 - 10000) × 100 = 200.000 VNĐ
    assert snapshot["summary"]["total_realized_profit"] == pytest.approx(200000)
    assert snapshot["holdings"] == []
    assert snapshot["summary"]["total_quantity"] == 0

    # Mua lại sau khi bán hết ⇒ vị thế mới, giá vốn reset.
    _buy(maria_session_factory, user_id, portfolio_id, quantity=50, price=11000, day="2026-01-03")
    snapshot = _snapshot(maria_session_factory, portfolio_id)
    assert snapshot["holdings"][0]["quantity"] == 50
    assert snapshot["holdings"][0]["average_cost"] == pytest.approx(11000)
    # Realized profit của lần bán trước vẫn được giữ.
    assert snapshot["summary"]["total_realized_profit"] == pytest.approx(200000)


def test_backdated_buy_recalculates_average_cost(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    user_id, portfolio_id = _make_portfolio(
        maria_engine, maria_session_factory, "backdated"
    )
    _buy(maria_session_factory, user_id, portfolio_id, quantity=100, price=11000, day="2026-01-10")
    # Giao dịch backdated (ngày cũ hơn) phải được sắp xếp lại theo ngày.
    _buy(maria_session_factory, user_id, portfolio_id, quantity=100, price=10000, day="2026-01-01")

    snapshot = _snapshot(maria_session_factory, portfolio_id)
    assert snapshot["holdings"][0]["quantity"] == 200
    assert snapshot["holdings"][0]["average_cost"] == pytest.approx(10500)
    assert snapshot["summary"]["total_cost"] == pytest.approx(2_100_000)


def test_fee_settings_applied_to_new_transaction(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    user_id, portfolio_id = _make_portfolio(
        maria_engine, maria_session_factory, "fee_settings"
    )
    db = maria_session_factory()
    try:
        user = db.get(User, user_id)
        update_portfolio_fee_settings(
            portfolio_id,
            {
                "buy_fee_rate": 0.15,
                "sell_fee_rate": 0.15,
                "sell_tax_rate": 0.1,
                "custody_fee": 0,
            },
            db,
            user,
        )
    finally:
        db.close()

    _buy(maria_session_factory, user_id, portfolio_id, quantity=100, price=10000, day="2026-01-01")
    snapshot = _snapshot(maria_session_factory, portfolio_id)

    # 1.000.000 × 0.15% = 1.500 ⇒ cost 1.001.500, average_cost 10.015.
    assert snapshot["summary"]["total_cost"] == pytest.approx(1_001_500)
    assert snapshot["holdings"][0]["average_cost"] == pytest.approx(10015)


def test_concurrent_update_and_delete_are_safe(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    user_id, portfolio_id = _make_portfolio(
        maria_engine, maria_session_factory, "conc_update"
    )
    _buy(maria_session_factory, user_id, portfolio_id, quantity=100, price=10000, day="2026-01-01")
    _buy(maria_session_factory, user_id, portfolio_id, quantity=100, price=11000, day="2026-01-02")
    buy_ids = [row[0] for row in _transaction_ids(maria_engine, portfolio_id)]

    barrier = threading.Barrier(2)
    results: list = []

    def update_worker():
        db = maria_session_factory()
        try:
            user = db.get(User, user_id)
            barrier.wait(timeout=10)
            try:
                update_transaction(
                    portfolio_id, buy_ids[0], {"quantity": 80}, db, user
                )
                results.append(("ok", None))
            except HTTPException as exc:
                results.append(("http_error", exc.status_code))
            except Exception as exc:  # noqa: BLE001
                results.append(("error", type(exc).__name__))
        finally:
            db.rollback()
            db.close()

    def delete_worker():
        db = maria_session_factory()
        try:
            user = db.get(User, user_id)
            barrier.wait(timeout=10)
            try:
                delete_transaction(portfolio_id, buy_ids[1], db, user)
                results.append(("ok", None))
            except HTTPException as exc:
                results.append(("http_error", exc.status_code))
            except Exception as exc:  # noqa: BLE001
                results.append(("error", type(exc).__name__))
        finally:
            db.rollback()
            db.close()

    threads = [
        threading.Thread(target=update_worker),
        threading.Thread(target=delete_worker),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert results, "Hai thread phải trả kết quả"
    assert all(outcome in ("ok", "http_error") for outcome, _ in results)
    assert all(
        code in (None, 400, 404, 409) for _, code in results
    ), f"Không được trả 500: {results}"

    snapshot = _snapshot(maria_session_factory, portfolio_id)
    assert snapshot["summary"]["total_quantity"] >= 0
    assert snapshot["holdings"][0]["quantity"] > 0
