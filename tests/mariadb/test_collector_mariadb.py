"""MariaDB thật — ADMIN05A: ingest tin tức/giá + hàng đợi thông báo bền vững.

Chạy trên ``stockmate_test`` (guard loopback + prefix test). Dùng **fake push
provider** — tuyệt đối không gửi push thật. Mọi SQL tương thích MariaDB 10.1.48.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading

import pytest
from sqlalchemy import text

from app.schemas.collector import PriceBatchRequest
from app.services import collector_service
from app.services.collector_auth import CollectorContext
from app.services.news_ingest import ingest_news_item_with_retry
from app.services.news_notify_queue import process_news_notify_queue
from app.services.push_service import (
    PushResult,
    ReceiptResult,
    set_push_provider,
)
from app.scripts.check_news_notifications import retry_news_notifications
from app.scripts.check_push_receipts import check_push_receipts

pytestmark = pytest.mark.mariadb


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class FakePushProvider:
    def __init__(
        self,
        result: PushResult | None = None,
        receipt_status: str = "ok",
    ) -> None:
        self.calls: list[dict] = []
        self.result = result or PushResult(ok=True, ticket_id="ticket-ok")
        self.receipt_status = receipt_status

    def send(self, token, title, message, data=None):
        self.calls.append({"token": token, "title": title, "data": data})
        return self.result

    def get_receipts(self, ticket_ids):
        return {
            ticket: ReceiptResult(
                ticket_id=ticket,
                status=self.receipt_status,
                error_code=None if self.receipt_status == "ok" else "Rejected",
            )
            for ticket in ticket_ids
        }


@pytest.fixture()
def fake_push():
    provider = FakePushProvider()
    set_push_provider(provider)
    try:
        yield provider
    finally:
        set_push_provider(None)


def _categories(engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO news_categories (name, slug, is_active) VALUES "
            "('Tất cả', 'tat-ca', 1), ('Tài chính', 'tai-chinh', 1)"
        )


def _user(engine, name: str) -> int:
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO users (username, email, password_hash, is_active) "
            "VALUES (%s, %s, 'x', 1)",
            (name, f"{name}@example.com"),
        )
        return int(
            conn.exec_driver_sql(
                "SELECT id FROM users WHERE username=%s", (name,)
            ).scalar()
        )


def _settings(engine, user_id: int, *, watchlist=1, news=1):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO notification_settings (user_id, news_notification, "
            "price_notification, watchlist_notification, system_notification) "
            "VALUES (%s, %s, 1, %s, 1)",
            (user_id, news, watchlist),
        )


def _device(engine, user_id: int, token: str):
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO push_devices (user_id, expo_push_token, platform, is_active) "
            "VALUES (%s, %s, 'android', 1)",
            (user_id, token),
        )


def _watch(engine, user_id: int, symbol: str):
    with engine.begin() as conn:
        stock_id = conn.exec_driver_sql(
            "SELECT id FROM stocks WHERE symbol=%s", (symbol,)
        ).scalar()
        conn.exec_driver_sql(
            "INSERT INTO watchlists (user_id, stock_id) VALUES (%s, %s)",
            (user_id, int(stock_id)),
        )


def _item(url: str, *, symbol="AAA", title="Tin AAA", published_at=None) -> dict:
    return {
        "source": "CafeF",
        "source_url": url,
        "source_url_hash": None,
        "stock_symbol": symbol,
        "title": title,
        "summary": "Tóm tắt",
        "published_at": published_at or _utcnow(),
        "content_type": "article",
    }


def _ingest(db, item, *, category_id=1):
    return ingest_news_item_with_retry(
        db,
        item=item,
        category_id=category_id,
        content="<p>Nội dung</p>",
        source_name="CafeF",
        attachments=[],
        has_hash=True,
        has_attachments=True,
        detail_fetched=True,
        has_notify_queue=True,
        enqueue_notify=True,
        max_notify_age_hours=48,
    )


def test_ingest_created_update_old_and_queue_once(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    _categories(maria_engine)
    db = maria_session_factory()
    try:
        url = "https://cafef.vn/tin-aaa.chn?utm_source=x"
        first = _ingest(db, _item(url))
        db.commit()
        assert first["created"] is True and first["notify_enqueued"] is True
        first_id = first["news_id"]

        # Gửi lại cùng URL + mã khác ⇒ cập nhật, gộp mã, KHÔNG xếp hàng lần nữa.
        again = _ingest(db, _item(url, symbol="BBB", title="Tin AAA cập nhật"))
        db.commit()
        assert again["created"] is False and again["notify_enqueued"] is False
        assert again["news_id"] == first_id

        # Tin lịch sử (cũ > 48h) ⇒ lưu nhưng không xếp hàng thông báo.
        old = _ingest(
            db,
            _item(
                "https://cafef.vn/tin-cu.chn",
                published_at=_utcnow() - timedelta(days=10),
            ),
        )
        db.commit()
        assert old["created"] is True and old["notify_enqueued"] is False
    finally:
        db.close()

    with maria_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM news").scalar() == 2
        assert (
            conn.exec_driver_sql("SELECT COUNT(*) FROM news_notify_queue").scalar()
            == 1
        )
        symbol = conn.exec_driver_sql(
            "SELECT stock_symbol FROM news WHERE id=%s", (first_id,)
        ).scalar()
        queue_news = conn.exec_driver_sql(
            "SELECT news_id, status FROM news_notify_queue"
        ).fetchone()
    assert symbol == "AAA,BBB"
    assert int(queue_news[0]) == first_id and queue_news[1] == "pending"


def test_concurrent_ingest_same_url_creates_one_row_one_queue(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    _categories(maria_engine)
    barrier = threading.Barrier(2)
    outcomes: list[dict] = []
    errors: list[str] = []

    def worker():
        db = maria_session_factory()
        try:
            barrier.wait(timeout=10)
            outcome = _ingest(db, _item("https://cafef.vn/tin-dua.chn", symbol="AAA"))
            db.commit()
            outcomes.append(outcome)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            errors.append(type(exc).__name__)
        finally:
            db.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert len(outcomes) == 2
    assert sum(1 for item in outcomes if item["created"]) == 1
    assert all(item["news_id"] is not None for item in outcomes)
    with maria_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM news").scalar() == 1
        assert (
            conn.exec_driver_sql("SELECT COUNT(*) FROM news_notify_queue").scalar()
            == 1
        )


def test_notify_queue_respects_settings_dedupe_retry_and_receipt(
    clean_db, seed_stocks, maria_engine, maria_session_factory, fake_push
):
    _categories(maria_engine)
    user_a = _user(maria_engine, "nq_a")
    user_b = _user(maria_engine, "nq_b")
    user_c = _user(maria_engine, "nq_c")
    _settings(maria_engine, user_a, watchlist=1)
    _settings(maria_engine, user_b, watchlist=0)  # tắt thông báo watchlist
    _device(maria_engine, user_a, "ExponentPushToken[nqa1]")
    _device(maria_engine, user_a, "ExponentPushToken[nqa2]")
    _device(maria_engine, user_b, "ExponentPushToken[nqb1]")
    _device(maria_engine, user_c, "ExponentPushToken[nqc1]")
    for user_id in (user_a, user_b, user_c):
        _watch(maria_engine, user_id, "AAA")

    db = maria_session_factory()
    try:
        first_news = _ingest(db, _item("https://cafef.vn/tin-1.chn", symbol="AAA"))
        db.commit()
    finally:
        db.close()
    assert first_news["created"] and first_news["notify_enqueued"]

    first = process_news_notify_queue(session_factory=maria_session_factory)
    assert first["checked"] == 1 and first["done"] == 1
    assert len(fake_push.calls) == 3  # A 2 thiết bị + C 1 thiết bị; B tắt setting
    with maria_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM news_push_logs").scalar() == 2

    # Worker chạy lại ⇒ không gửi thêm (hàng đợi done + log UNIQUE dedup).
    second = process_news_notify_queue(session_factory=maria_session_factory)
    assert second["checked"] == 0
    assert len(fake_push.calls) == 3

    # Phân biệt trạng thái gửi Expo (status) và nhận trên thiết bị (receipt_status).
    receipt_stats = check_push_receipts(session_factory=maria_session_factory)
    assert receipt_stats["receipts_ok"] >= 2
    with maria_engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT status, receipt_status, ticket_id FROM news_push_logs"
        ).fetchall()
    assert len(rows) == 2
    assert all(row[0] == "sent" for row in rows)
    assert all(row[1] == "ok" for row in rows)
    assert all(row[2] for row in rows)

    # Push lỗi retryable ⇒ log giữ failed + next_retry_at; retry gửi đúng 1 lần.
    failing = FakePushProvider(
        result=PushResult(ok=False, error_code="ProviderError", retryable=True)
    )
    set_push_provider(failing)
    db = maria_session_factory()
    try:
        second_news = _ingest(db, _item("https://cafef.vn/tin-2.chn", symbol="AAA"))
        db.commit()
    finally:
        db.close()
    assert second_news["notify_enqueued"]
    process_news_notify_queue(session_factory=maria_session_factory)
    assert len(failing.calls) == 3
    with maria_engine.connect() as conn:
        failed_rows = conn.exec_driver_sql(
            "SELECT status, attempts, next_retry_at FROM news_push_logs "
            "WHERE news_id=%s",
            (second_news["news_id"],),
        ).fetchall()
        assert len(failed_rows) == 2
        assert all(row[0] == "failed" and row[1] == 1 for row in failed_rows)
        assert all(row[2] is not None for row in failed_rows)
        assert (
            conn.exec_driver_sql(
                "SELECT COUNT(*) FROM news_notify_queue"
            ).scalar()
            == 2
        )

    # Cho log đến hạn retry + provider thành công ⇒ gửi lại, không tạo log trùng.
    with maria_engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE news_push_logs SET next_retry_at = %s WHERE news_id = %s",
            (_utcnow() - timedelta(minutes=1), second_news["news_id"]),
        )
    retry_provider = FakePushProvider(
        result=PushResult(ok=True, ticket_id="ticket-retry")
    )
    set_push_provider(retry_provider)
    retried = retry_news_notifications(session_factory=maria_session_factory)
    assert retried["sent"] == 2
    assert len(retry_provider.calls) == 3
    again = retry_news_notifications(session_factory=maria_session_factory)
    assert again["sent"] == 0
    assert len(retry_provider.calls) == 3
    with maria_engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM news_push_logs").scalar() == 4


def test_prices_ingest_on_mariadb(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    ctx = CollectorContext(
        collector_id="collector-maria",
        name="Maria Test",
        body=b"",
        nonce="nonce-test",
        timestamp=0,
    )
    payload = PriceBatchRequest.model_validate(
        {
            "batch_id": "batch-maria-01",
            "prices": [
                {
                    "symbol": "AAA",
                    "reference_price": 11000,
                    "current_price": 10500,
                    "change_percent": -4.5455,
                },
                {"symbol": "ZZZ", "current_price": 1},
            ],
        }
    )
    db = maria_session_factory()
    try:
        result = collector_service.ingest_prices_batch(db, ctx, payload)
    finally:
        db.close()
    assert result["received"] == 2 and result["updated"] == 1
    assert result["skipped"] == 1 and result["unknown_symbols"] == ["ZZZ"]
    assert result["failed"] == 0
    with maria_engine.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT reference_price, current_price, change_percent "
            "FROM stocks WHERE symbol='AAA'"
        ).fetchone()
        ccc = conn.exec_driver_sql(
            "SELECT current_price FROM stocks WHERE symbol='CCC'"
        ).scalar()
    assert float(row[0]) == 11000 and float(row[1]) == 10500
    assert abs(float(row[2]) + 4.5455) < 1e-3
    assert ccc is None


def test_prices_concurrent_stale_timestamp_cannot_overwrite_newer(
    clean_db, seed_stocks, maria_engine, maria_session_factory
):
    """ADMIN05B: 2 tiến trình ingest đồng thời — giá cũ không được ghi đè giá mới."""
    ctx = CollectorContext(
        collector_id="collector-maria",
        name="Maria Test",
        body=b"",
        nonce="nonce-test",
        timestamp=0,
    )
    newer = datetime(2026, 12, 19, 4, 0, 0)
    older = datetime(2026, 12, 19, 3, 0, 0)
    barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[Exception] = []

    def worker(source_time, price):
        db = maria_session_factory()
        try:
            barrier.wait(timeout=10)
            payload = PriceBatchRequest.model_validate(
                {
                    "batch_id": "batch-maria-conc",
                    "prices": [
                        {
                            "symbol": "AAA",
                            "reference_price": 11000,
                            "current_price": price,
                            "source_time": source_time.isoformat(),
                            "fetched_at": source_time.isoformat(),
                        }
                    ],
                }
            )
            results.append(collector_service.ingest_prices_batch(db, ctx, payload))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            db.close()

    threads = [
        threading.Thread(target=worker, args=(newer, 11000)),
        threading.Thread(target=worker, args=(older, 9900)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors, errors
    assert len(results) == 2
    with maria_engine.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT current_price, price_source_at, price_fetched_at "
            "FROM stocks WHERE symbol='AAA'"
        ).fetchone()
    assert float(row[0]) == 11000
    assert str(row[1]).startswith("2026-12-19 04:00:00")
    assert str(row[2]).startswith("2026-12-19 04:00:00")

    # Gửi lại giá cũ hơn nữa sau khi đã có giá mới ⇒ bị bỏ qua (stale_skipped).
    db = maria_session_factory()
    try:
        stale_payload = PriceBatchRequest.model_validate(
            {
                "batch_id": "batch-maria-stale",
                "prices": [
                    {
                        "symbol": "AAA",
                        "reference_price": 11000,
                        "current_price": 9000,
                        "source_time": "2026-12-19T02:00:00",
                    }
                ],
            }
        )
        stale_result = collector_service.ingest_prices_batch(db, ctx, stale_payload)
    finally:
        db.close()
    assert stale_result["updated"] == 0
    assert stale_result["stale_skipped"] == 1
    with maria_engine.connect() as conn:
        assert (
            float(
                conn.exec_driver_sql(
                    "SELECT current_price FROM stocks WHERE symbol='AAA'"
                ).scalar()
            )
            == 11000
        )
