"""Rà soát index trên MariaDB thật bằng EXPLAIN (Phase 02C — Task 11).

Mục tiêu: xác nhận các truy vấn thường dùng **có index phù hợp**, không tạo index
trùng lặp. Không tuyên bố hiệu năng production — chỉ dữ liệu giả lập local.

Ghi chú: MariaDB có thể chọn full scan khi bảng quá nhỏ ⇒ test chèn đủ dữ liệu và
chạy ``ANALYZE TABLE`` trước khi EXPLAIN.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.mariadb


@pytest.fixture()
def indexed_db(seed_stocks, maria_engine):
    """Chèn dữ liệu đủ lớn để optimizer cân nhắc index."""
    with maria_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (username, email, password_hash) VALUES "
                "('idx_user', 'idx@example.test', 'x')"
            )
        )
        user_id = conn.execute(
            text("SELECT id FROM users WHERE username = 'idx_user'")
        ).scalar()

        # 40 user × 20 phiên = 800 (user_id=1 có 20 dòng ⇒ index có ý nghĩa).
        user_ids = [user_id]
        for index in range(2, 41):
            conn.execute(
                text(
                    "INSERT INTO users (username, email, password_hash) VALUES "
                    "(:u, :e, 'x')"
                ),
                {"u": f"idx_user_{index}", "e": f"idx{index}@example.test"},
            )
            user_ids.append(
                conn.execute(
                    text("SELECT id FROM users WHERE username = :u"),
                    {"u": f"idx_user_{index}"},
                ).scalar()
            )

        values = []
        for index in range(800):
            owner = user_ids[index % len(user_ids)]
            values.append(
                f"({owner}, 'hash-{index}', 'fam-{index}', "
                f"DATE_SUB(NOW(), INTERVAL {400 - index} DAY), "
                f"DATE_SUB(NOW(), INTERVAL {400 - index} DAY), "
                f"DATE_ADD(NOW(), INTERVAL {index - 400} DAY))"
            )
        conn.execute(
            text(
                "INSERT INTO user_sessions (user_id, refresh_token_hash, "
                "token_family_id, created_at, last_used_at, expires_at) VALUES "
                + ",".join(values)
            )
        )

        # 800 thông báo cho cùng user.
        notifications = ",".join(
            f"({user_id}, 'AAA', 'price', 'T{index}', 'B{index}', "
            f"{index % 2}, NOW())"
            for index in range(800)
        )
        conn.execute(
            text(
                "INSERT INTO notifications (user_id, symbol, notification_type, "
                "title, message, is_read, created_at) VALUES " + notifications
            )
        )

        # 600 điểm giá cho 1 mã trong 600 ngày.
        stock_id = conn.execute(
            text("SELECT id FROM stocks WHERE symbol = 'AAA'")
        ).scalar()
        prices = ",".join(
            f"({stock_id}, DATE_SUB('2026-12-31', INTERVAL {index} DAY), "
            f"{1000 + index}, {1000 + index})"
            for index in range(600)
        )
        conn.execute(
            text(
                "INSERT INTO stock_prices (stock_id, trading_date, close_price, "
                "volume) VALUES " + prices
            )
        )

        # 400 tin tức.
        news = ",".join(
            f"('Tin {index}', 'Noi dung', NOW() - INTERVAL {index} MINUTE)"
            for index in range(400)
        )
        conn.execute(text("INSERT INTO news (title, content, published_at) VALUES " + news))

        for table in (
            "user_sessions",
            "notifications",
            "stock_prices",
            "news",
            "stocks",
            "users",
        ):
            conn.execute(text(f"ANALYZE TABLE {table}"))
    return maria_engine


def _explain(engine, sql: str, params: dict | None = None) -> dict:
    with engine.connect() as conn:
        row = conn.execute(text("EXPLAIN " + sql), params or {}).mappings().first()
    return dict(row)


def test_session_lookup_uses_unique_index(indexed_db):
    plan = _explain(
        indexed_db,
        "SELECT id FROM user_sessions WHERE refresh_token_hash = :h",
        {"h": "hash-10"},
    )
    assert plan["key"] is not None
    assert plan["type"] in ("const", "eq_ref", "ref")


def test_session_cleanup_uses_expires_index(indexed_db):
    plan = _explain(
        indexed_db,
        "SELECT id FROM user_sessions WHERE expires_at < NOW()",
    )
    assert plan["key"] == "idx_user_sessions_expires"


def test_sessions_by_user_uses_user_index(indexed_db):
    plan = _explain(
        indexed_db,
        "SELECT id FROM user_sessions WHERE user_id = 1 AND revoked_at IS NULL",
    )
    assert plan["key"] is not None


def test_notifications_by_user_status_uses_index(indexed_db):
    plan = _explain(
        indexed_db,
        "SELECT id FROM notifications WHERE user_id = 1 AND is_read = 0 "
        "ORDER BY created_at DESC LIMIT 20",
    )
    assert plan["key"] is not None
    assert plan["key"] in (
        "idx_notifications_user_read",
        "idx_notifications_user_created",
    )


def test_price_history_range_uses_index(indexed_db):
    plan = _explain(
        indexed_db,
        "SELECT close_price FROM stock_prices WHERE stock_id = 1 "
        "AND trading_date BETWEEN '2026-11-01' AND '2026-11-30'",
    )
    assert plan["key"] is not None
    assert plan["type"] in ("range", "ref")


def test_stock_symbol_lookup_uses_unique_index(indexed_db):
    plan = _explain(indexed_db, "SELECT id FROM stocks WHERE symbol = 'AAA'")
    assert plan["key"] is not None
    assert plan["type"] in ("const", "eq_ref")


def test_news_by_published_date_uses_index(indexed_db):
    plan = _explain(
        indexed_db,
        "SELECT id FROM news WHERE published_at >= '2026-01-01' "
        "ORDER BY published_at DESC LIMIT 20",
    )
    assert plan["key"] is not None


def test_no_duplicate_index_definitions(indexed_db):
    """Không có 2 index cùng thứ tự cột trên cùng bảng (tránh index dư thừa)."""
    with indexed_db.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT table_name, index_name, GROUP_CONCAT(column_name "
                "ORDER BY seq_in_index) AS cols "
                "FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() "
                "AND table_name IN ('user_sessions','notifications','stocks',"
                "'stock_prices','stock_financials','price_alerts','watchlists') "
                "GROUP BY table_name, index_name"
            )
        ).all()
    seen: dict[tuple[str, str], str] = {}
    duplicates = []
    for table_name, index_name, cols in rows:
        key = (table_name, cols)
        if key in seen:
            duplicates.append((table_name, seen[key], index_name, cols))
        else:
            seen[key] = index_name
    assert not duplicates, duplicates

