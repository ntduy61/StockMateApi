"""Test ghi đồng thời vào cùng portfolio trên MariaDB (Phase 02D / Task 13).

Dùng 2 Session/connection độc lập + 2 thread. `create_transaction` phải khoá
row `investment_portfolios` bằng `SELECT ... FOR UPDATE` để hai lệnh SELL
không cùng đọc quantity cũ.
"""

from __future__ import annotations

import threading

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.api.v1.endpoints.portfolio import calculate_portfolio, create_transaction
from app.models.models import User

pytestmark = pytest.mark.mariadb


def _setup_user_portfolio(engine, factory):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash, is_active) "
            "VALUES ('conc_user', 'conc@example.com', 'x', 1)"
        )
        user_id = int(
            conn.exec_driver_sql(
                "SELECT id FROM users WHERE username='conc_user'"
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

    db = factory()
    try:
        user = db.get(User, user_id)
        create_transaction(
            portfolio_id,
            {
                "symbol": "AAA",
                "transaction_type": "BUY",
                "quantity": 100,
                "price": 11000,
                "transaction_date": "2026-01-01",
            },
            db,
            user,
        )
    finally:
        db.close()
    return user_id, portfolio_id


def _run_two(factory, user_id, portfolio_id, payloads):
    barrier = threading.Barrier(2)
    results: list = []

    def worker(payload):
        db = factory()
        try:
            user = db.get(User, user_id)
            barrier.wait(timeout=10)
            try:
                create_transaction(portfolio_id, payload, db, user)
                results.append(("ok", None))
            except HTTPException as exc:
                results.append(("http_error", exc.status_code))
            except Exception as exc:  # noqa: BLE001
                results.append(("error", type(exc).__name__))
        finally:
            db.rollback()
            db.close()

    threads = [threading.Thread(target=worker, args=(p,)) for p in payloads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    return results


def test_concurrent_sell_cannot_oversell(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    user_id, portfolio_id = _setup_user_portfolio(maria_engine, maria_session_factory)

    results = _run_two(
        maria_session_factory,
        user_id,
        portfolio_id,
        [
            {
                "symbol": "AAA",
                "transaction_type": "SELL",
                "quantity": 100,
                "price": 12000,
                "transaction_date": "2026-01-02",
            },
            {
                "symbol": "AAA",
                "transaction_type": "SELL",
                "quantity": 100,
                "price": 12000,
                "transaction_date": "2026-01-02",
            },
        ],
    )

    assert sorted(status for status, _ in results) == ["http_error", "ok"]
    http_status = [code for status, code in results if status == "http_error"][0]
    assert http_status in (400, 409)

    db = maria_session_factory()
    try:
        calculated = calculate_portfolio(db, portfolio_id)
        assert calculated["summary"]["total_quantity"] == 0
        assert calculated["summary"]["total_quantity"] >= 0
        sells = db.execute(
            text(
                "SELECT COUNT(*) FROM investment_transactions "
                "WHERE portfolio_id=:p AND transaction_type='SELL'"
            ),
            {"p": portfolio_id},
        ).scalar()
        assert sells == 1
    finally:
        db.close()


def test_concurrent_buy_and_sell_never_negative(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    user_id, portfolio_id = _setup_user_portfolio(maria_engine, maria_session_factory)

    results = _run_two(
        maria_session_factory,
        user_id,
        portfolio_id,
        [
            {
                "symbol": "AAA",
                "transaction_type": "BUY",
                "quantity": 50,
                "price": 11000,
                "transaction_date": "2026-01-03",
            },
            {
                "symbol": "AAA",
                "transaction_type": "SELL",
                "quantity": 100,
                "price": 12000,
                "transaction_date": "2026-01-03",
            },
        ],
    )
    assert len(results) == 2

    db = maria_session_factory()
    try:
        calculated = calculate_portfolio(db, portfolio_id)
        assert calculated["summary"]["total_quantity"] >= 0
        assert calculated["summary"]["total_quantity"] in (0, 150)
    finally:
        db.close()
