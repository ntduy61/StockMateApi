"""API Collector (ADMIN05A / TASK 02) — test offline trên SQLite in-memory.

Kiểm tra: feature flag mặc định tắt, xác thực HMAC riêng collector (không dùng
JWT admin), chống replay, giới hạn request, schema validation, lease job chống
chạy trùng, idempotency, ingest tin tức + hàng đợi thông báo cùng transaction,
ingest giá, cô lập lỗi từng item và không nhận lệnh SQL/shell.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import secrets
import time

import pytest
from sqlalchemy import text

from app.core.security import create_access_token
from app.services import collector_service as service
from app.services.collector_auth import (
    HEADER_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    derive_collector_secret,
    sign_request,
)

TEST_MASTER_KEY = "unit-test-only-collector-master-0123456789abcdef"
COLLECTOR_ID = "collector-test-01"
OTHER_COLLECTOR = "collector-test-02"


def _enable(env, **overrides):
    values = {
        "COLLECTOR_API_ENABLED": "true",
        "COLLECTOR_MASTER_KEY": TEST_MASTER_KEY,
        "COLLECTOR_RATE_LIMIT_PER_MINUTE": "1000",
    }
    values.update({key: str(value) for key, value in overrides.items()})
    return env(**values)


def _seed_credential(session_factory, collector_id=COLLECTOR_ID, *, active=True):
    db = session_factory()
    try:
        db.execute(
            text(
                "INSERT OR IGNORE INTO collector_credentials "
                "(collector_id, name, is_active) VALUES (:cid, :name, :active)"
            ),
            {"cid": collector_id, "name": collector_id, "active": 1 if active else 0},
        )
        db.commit()
    finally:
        db.close()


def _signed_headers(
    method: str,
    path: str,
    body: bytes,
    *,
    collector_id: str = COLLECTOR_ID,
    secret: str | None = None,
    timestamp: str | None = None,
    nonce: str | None = None,
):
    secret = secret or derive_collector_secret(TEST_MASTER_KEY, collector_id)
    timestamp = timestamp or str(int(time.time()))
    nonce = nonce or secrets.token_hex(16)
    signature = sign_request(
        secret,
        method=method,
        path=path,
        timestamp=timestamp,
        nonce=nonce,
        body=body,
    )
    return {
        HEADER_ID: collector_id,
        HEADER_TIMESTAMP: timestamp,
        HEADER_NONCE: nonce,
        HEADER_SIGNATURE: signature,
        "Content-Type": "application/json",
    }


def _request(
    client,
    method: str,
    path: str,
    payload=None,
    *,
    collector_id: str = COLLECTOR_ID,
    secret: str | None = None,
    timestamp: str | None = None,
    nonce: str | None = None,
    raw_body: bytes | None = None,
    extra_headers: dict | None = None,
):
    if raw_body is not None:
        body = raw_body
    elif payload is not None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    else:
        body = b""
    headers = _signed_headers(
        method,
        path,
        body,
        collector_id=collector_id,
        secret=secret,
        timestamp=timestamp,
        nonce=nonce,
    )
    if extra_headers:
        headers.update(extra_headers)
    return client.request(method, path, content=body, headers=headers)


def _seed_categories(session_factory):
    db = session_factory()
    try:
        db.execute(
            text(
                "INSERT OR IGNORE INTO news_categories (name, slug, is_active) "
                "VALUES ('Tất cả', 'tat-ca', 1), ('Tài chính', 'tai-chinh', 1)"
            )
        )
        db.commit()
    finally:
        db.close()


def _seed_stocks(session_factory):
    db = session_factory()
    try:
        db.execute(
            text(
                "INSERT OR IGNORE INTO stocks (symbol, name, exchange) "
                "VALUES ('FPT', 'FPT Corp', 'HOSE'), ('VNM', 'Vinamilk', 'HOSE')"
            )
        )
        fpt_id = db.execute(
            text("SELECT id FROM stocks WHERE symbol = 'FPT'")
        ).scalar()
        db.execute(
            text(
                "INSERT OR IGNORE INTO watchlists (user_id, stock_id) "
                "VALUES (1, :stock_id)"
            ),
            {"stock_id": int(fpt_id)},
        )
        db.commit()
    finally:
        db.close()


def _news_item(url: str, *, title="Tin FPT", symbol="FPT", published_at=None, **extra):
    stamp = published_at or datetime.now(timezone.utc)
    item = {
        "source": "CafeF",
        "source_url": url,
        "title": title,
        "stock_symbol": symbol,
        "content_type": "article",
        "cafef_news_type": 0,
        "published_at": stamp.isoformat() if hasattr(stamp, "isoformat") else str(stamp),
    }
    item.update(extra)
    return item


def test_feature_flag_default_off_returns_404(api_client):
    client, _factory = api_client
    # Không bật flag (mặc định TẮT trong Settings).
    response = _request(client, "GET", "/api/collector/config")
    assert response.status_code == 404
    response = _request(
        client,
        "POST",
        "/api/collector/heartbeat",
        {"collector_version": "1.0.0"},
    )
    assert response.status_code == 404


def test_heartbeat_auth_signature_replay_timestamp_and_admin_jwt(
    api_client, settings_env
):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    payload = {
        "collector_version": "1.0.0",
        "hostname": "collector-test",
        "queue": {"pending": 2, "bytes": 1024, "oldest_age_seconds": 5},
    }

    # Chữ ký đúng ⇒ 200 + ghi DB.
    response = _request(client, "POST", "/api/collector/heartbeat", payload)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["ok"] is True and data["collector_id"] == COLLECTOR_ID
    db = factory()
    try:
        count = db.execute(text("SELECT COUNT(*) FROM collector_heartbeats")).scalar()
        assert int(count) == 1
        last_seen = db.execute(
            text(
                "SELECT last_seen_at FROM collector_credentials WHERE collector_id = :cid"
            ),
            {"cid": COLLECTOR_ID},
        ).scalar()
        assert last_seen is not None
    finally:
        db.close()

    # Sai secret ⇒ 401 (không lộ chi tiết).
    response = _request(
        client, "POST", "/api/collector/heartbeat", payload, secret="0" * 64
    )
    assert response.status_code == 401
    assert response.json()["detail"] == "Xác thực collector thất bại"

    # Thiếu header ⇒ 401.
    response = client.post("/api/collector/heartbeat", json=payload)
    assert response.status_code == 401

    # JWT admin không được chấp nhận cho endpoint collector.
    user = type("U", (), {"id": 1, "role": "admin"})()
    admin_token = create_access_token(user)
    response = client.post(
        "/api/collector/heartbeat",
        content=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {admin_token}",
        },
    )
    assert response.status_code == 401

    # Timestamp ngoài cửa sổ ⇒ 401.
    old_ts = str(int(time.time()) - 3600)
    response = _request(
        client, "POST", "/api/collector/heartbeat", payload, timestamp=old_ts
    )
    assert response.status_code == 401

    # Replay cùng nonce (chữ ký hợp lệ lần đầu) ⇒ lần 2 bị từ chối.
    nonce = secrets.token_hex(12)
    first = _request(
        client, "POST", "/api/collector/heartbeat", payload, nonce=nonce
    )
    assert first.status_code == 200
    replay = _request(
        client, "POST", "/api/collector/heartbeat", payload, nonce=nonce
    )
    assert replay.status_code == 401

    # Sửa body sau khi ký ⇒ chữ ký không khớp.
    body = json.dumps(payload).encode("utf-8")
    headers = _signed_headers("POST", "/api/collector/heartbeat", body)
    tampered = json.dumps({**payload, "queue": {"pending": 999}}).encode("utf-8")
    response = client.post(
        "/api/collector/heartbeat", content=tampered, headers=headers
    )
    assert response.status_code == 401


def test_revoked_credential_is_rejected(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    ok = _request(
        client, "POST", "/api/collector/heartbeat", {"collector_version": "1.0.0"}
    )
    assert ok.status_code == 200
    db = factory()
    try:
        db.execute(
            text(
                "UPDATE collector_credentials SET is_active = 0, revoked_at = :now "
                "WHERE collector_id = :cid"
            ),
            {
                "cid": COLLECTOR_ID,
                "now": datetime.now(timezone.utc).replace(tzinfo=None),
            },
        )
        db.commit()
    finally:
        db.close()
    denied = _request(
        client, "POST", "/api/collector/heartbeat", {"collector_version": "1.0.0"}
    )
    assert denied.status_code == 401


def test_rate_limit_per_collector_returns_429(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env, COLLECTOR_RATE_LIMIT_PER_MINUTE=2)
    _seed_credential(factory)
    payload = {"collector_version": "1.0.0"}
    statuses = [
        _request(client, "POST", "/api/collector/heartbeat", payload).status_code
        for _ in range(3)
    ]
    assert statuses[:2] == [200, 200]
    assert statuses[2] == 429


def test_config_and_schema_validation(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env, COLLECTOR_MAX_BODY_BYTES=2048)
    _seed_credential(factory)
    _seed_categories(factory)
    _seed_stocks(factory)

    config = _request(client, "GET", "/api/collector/config")
    assert config.status_code == 200
    data = config.json()
    assert "FPT" in data["news"]["symbols"]
    assert data["prices"]["total_symbols"] == 2
    raw = config.text
    assert TEST_MASTER_KEY not in raw
    assert "secret" not in raw.lower()
    assert "password" not in raw.lower()

    # Trường lạ (SQL/shell) ⇒ 422 do extra="forbid".
    bad = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-000001",
            "items": [_news_item("https://cafef.vn/a.chn")],
            "sql": "DROP TABLE news",
        },
    )
    assert bad.status_code == 422

    # URL không an toàn ⇒ 422.
    for bad_url in ("javascript:alert(1)", "file:///etc/passwd", "http://127.0.0.1/x"):
        response = _request(
            client,
            "POST",
            "/api/collector/news",
            {"batch_id": "batch-000002", "items": [_news_item(bad_url)]},
        )
        assert response.status_code == 422, bad_url

    # Body quá giới hạn ⇒ 413.
    huge = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-000003",
            "items": [_news_item("https://cafef.vn/b.chn", content="x" * 4000)],
        },
    )
    assert huge.status_code == 413

    # Query string không được hỗ trợ.
    unsigned = client.get("/api/collector/config?debug=1")
    assert unsigned.status_code in (400, 401, 404)


def test_job_claim_lease_anti_duplicate_and_result_flow(api_client, settings_env):
    client, factory = api_client
    _enable(
        settings_env,
        COLLECTOR_NEWS_INTERVAL_MINUTES=15,
        COLLECTOR_PRICES_INTERVAL_MINUTES=5,
        COLLECTOR_JOB_MAX_ATTEMPTS=3,
    )
    _seed_credential(factory, COLLECTOR_ID)
    _seed_credential(factory, OTHER_COLLECTOR)
    _seed_stocks(factory)

    first = _request(
        client,
        "POST",
        "/api/collector/jobs/claim",
        {"job_types": ["news"], "lease_seconds": 300},
    )
    assert first.status_code == 200, first.text
    job = first.json()["job"]
    assert job is not None and job["job_type"] == "news"
    assert "FPT" in job["payload"]["symbols"]
    assert job["attempts"] == 1 and job["lease_expires_at"]

    # Chạy lại claim khi lease còn hạn ⇒ không nhận job thứ hai, không tạo job mới.
    second = _request(
        client, "POST", "/api/collector/jobs/claim", {"job_types": ["news"]}
    )
    assert second.status_code == 200 and second.json()["job"] is None
    db = factory()
    try:
        total = db.execute(
            text("SELECT COUNT(*) FROM collector_jobs WHERE job_type = 'news'")
        ).scalar()
        assert int(total) == 1
    finally:
        db.close()

    # Collector khác báo cáo job không thuộc quyền ⇒ 409.
    denied = _request(
        client,
        "POST",
        f"/api/collector/jobs/{job['job_id']}/result",
        {"status": "success", "records_affected": 1},
        collector_id=OTHER_COLLECTOR,
    )
    assert denied.status_code == 409

    # Báo cáo thành công + báo lại (retry mạng) ⇒ idempotent.
    report = _request(
        client,
        "POST",
        f"/api/collector/jobs/{job['job_id']}/result",
        {
            "status": "success",
            "records_affected": 10,
            "failed": 0,
            "duration_ms": 1200,
            "stats": {"created": 3},
            "lease_token": job["lease_token"],
        },
    )
    assert report.status_code == 200, report.text
    assert report.json()["status"] == "done"
    again = _request(
        client,
        "POST",
        f"/api/collector/jobs/{job['job_id']}/result",
        {
            "status": "success",
            "records_affected": 10,
            "lease_token": job["lease_token"],
        },
    )
    assert again.status_code == 200 and again.json()["already_reported"] is True
    db = factory()
    try:
        results = db.execute(
            text("SELECT COUNT(*) FROM collector_sync_results")
        ).scalar()
        assert int(results) == 1
        sync_logs = db.execute(
            text("SELECT COUNT(*) FROM sync_logs WHERE task_name = 'collector_news'")
        ).scalar()
        assert int(sync_logs) == 1
    finally:
        db.close()

    # Job giá: lease hết hạn ⇒ collector khác được claim lại (attempts tăng).
    prices = _request(
        client, "POST", "/api/collector/jobs/claim", {"job_types": ["prices"]}
    )
    prices_job = prices.json()["job"]
    assert prices_job is not None and prices_job["job_type"] == "prices"
    db = factory()
    try:
        reclaimed = service.claim_job(
            db,
            OTHER_COLLECTOR,
            ["prices"],
            now=datetime.now(timezone.utc).replace(tzinfo=None)
            + timedelta(minutes=30),
            auto_create=False,
        )
        assert reclaimed is not None
        assert reclaimed["job_id"] == prices_job["job_id"]
        assert reclaimed["attempts"] == 2
    finally:
        db.close()

    # Báo cáo thất bại: attempts 2 < 3 ⇒ requeue; lần 3 thất bại ⇒ failed cuối.
    fail1 = _request(
        client,
        "POST",
        f"/api/collector/jobs/{prices_job['job_id']}/result",
        {
            "status": "failed",
            "message": "nguồn lỗi",
            "lease_token": reclaimed["lease_token"],
        },
        collector_id=OTHER_COLLECTOR,
    )
    assert fail1.status_code == 200 and fail1.json()["will_retry"] is True
    retry_claim = _request(
        client,
        "POST",
        "/api/collector/jobs/claim",
        {"job_types": ["prices"]},
        collector_id=OTHER_COLLECTOR,
    )
    retry_job = retry_claim.json()["job"]
    assert retry_job["job_id"] == prices_job["job_id"] and retry_job["attempts"] == 3
    fail2 = _request(
        client,
        "POST",
        f"/api/collector/jobs/{prices_job['job_id']}/result",
        {
            "status": "failed",
            "message": "lỗi lần 3",
            "lease_token": retry_job["lease_token"],
        },
        collector_id=OTHER_COLLECTOR,
    )
    assert fail2.status_code == 200
    assert fail2.json()["will_retry"] is False and fail2.json()["status"] == "failed"


def test_news_ingest_idempotent_queue_dedupe_and_history(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    _seed_categories(factory)
    fresh = datetime.now(timezone.utc)
    old = fresh - timedelta(hours=120)

    first = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-news-01",
            "items": [
                _news_item(
                    "https://cafef.vn/tin-a.chn?utm_source=abc",
                    symbol="FPT",
                    title="Tin A",
                    summary="Tóm tắt A",
                    content="<p>Nội dung A</p>",
                    attachments=[
                        {
                            "file_name": "bctc.pdf",
                            "file_url": "https://cafef.vn/bctc.pdf",
                            "file_type": "pdf",
                        }
                    ],
                ),
                _news_item(
                    "https://cafef.vn/tin-a.chn",
                    symbol="MWG",
                    title="Tin A",
                    summary=None,
                    content=None,
                ),
            ],
        },
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["received"] == 2 and body["deduplicated"] == 1
    assert body["created"] == 1 and body["updated"] == 0
    assert body["notify_enqueued"] == 1 and body["failed"] == 0
    news_id = body["news_ids"][0]

    db = factory()
    try:
        row = db.execute(
            text(
                "SELECT id, stock_symbol, source_url, content FROM news WHERE id = :id"
            ),
            {"id": news_id},
        ).mappings().first()
        assert row["stock_symbol"] == "FPT,MWG"
        assert row["source_url"] == "https://cafef.vn/tin-a.chn"
        assert row["content"] == "<p>Nội dung A</p>"
        attachments = db.execute(
            text("SELECT COUNT(*) FROM news_attachments WHERE news_id = :id"),
            {"id": news_id},
        ).scalar()
        assert int(attachments) == 1
        queue_rows = (
            db.execute(text("SELECT news_id, status FROM news_notify_queue"))
            .mappings()
            .all()
        )
        assert len(queue_rows) == 1
        assert int(queue_rows[0]["news_id"]) == news_id
        assert queue_rows[0]["status"] == "pending"
    finally:
        db.close()

    # Gửi lại cùng dữ liệu (batch khác) ⇒ idempotent, không tạo tin/hàng đợi mới.
    resend = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-news-02",
            "items": [_news_item("https://cafef.vn/tin-a.chn", symbol="FPT", title="Tin A")],
        },
    )
    assert resend.status_code == 200
    assert resend.json()["created"] == 0
    assert resend.json()["updated"] == 1
    assert resend.json()["notify_enqueued"] == 0

    # Cập nhật tin đã có (mã mới + tiêu đề mới) ⇒ gộp mã, KHÔNG xếp hàng notify.
    update = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-news-03",
            "items": [
                _news_item("https://cafef.vn/tin-a.chn", symbol="VNM", title="Tin A cập nhật")
            ],
        },
    )
    assert update.json()["created"] == 0 and update.json()["notify_enqueued"] == 0

    # Tin lịch sử (cũ > 48h) ⇒ vẫn lưu nhưng KHÔNG xếp hàng thông báo.
    history = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-news-04",
            "items": [_news_item("https://cafef.vn/tin-cu.chn", published_at=old.isoformat())],
        },
    )
    assert history.json()["created"] == 1
    assert history.json()["notify_enqueued"] == 0

    # Một item lỗi danh mục không làm hỏng item hợp lệ còn lại.
    mixed = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-news-05",
            "items": [
                _news_item("https://cafef.vn/tin-x.chn", category_slug="khong-ton-tai"),
                _news_item("https://cafef.vn/tin-b.chn", symbol="VNM", title="Tin B"),
            ],
        },
    )
    mixed_body = mixed.json()
    assert mixed_body["created"] == 1 and mixed_body["failed"] == 1
    assert mixed_body["errors"][0]["error"] == "unknown_category"

    db = factory()
    try:
        news_count = db.execute(text("SELECT COUNT(*) FROM news")).scalar()
        queue_count = db.execute(
            text("SELECT COUNT(*) FROM news_notify_queue")
        ).scalar()
        symbol = db.execute(
            text("SELECT stock_symbol FROM news WHERE id = :id"), {"id": news_id}
        ).scalar()
    finally:
        db.close()
    assert int(news_count) == 3  # Tin A + tin lịch sử + Tin B
    assert int(queue_count) == 2  # Tin A + Tin B (không có tin lịch sử)
    assert symbol == "FPT,MWG,VNM"


def test_news_ingest_rollback_isolation_and_queue_atomic(
    api_client, settings_env, monkeypatch
):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    _seed_categories(factory)

    import app.services.news_ingest as news_ingest_module

    original = news_ingest_module.ingest_news_item

    def flaky_ingest(db, **kwargs):
        if "fail" in str(kwargs["item"].get("source_url")):
            raise RuntimeError("mô phỏng lỗi DB")
        return original(db, **kwargs)

    monkeypatch.setattr(news_ingest_module, "ingest_news_item", flaky_ingest)
    response = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-news-flaky",
            "items": [
                _news_item("https://cafef.vn/ok-1.chn", title="OK 1"),
                _news_item("https://cafef.vn/fail-2.chn", title="FAIL 2"),
                _news_item("https://cafef.vn/ok-3.chn", title="OK 3"),
            ],
        },
    )
    body = response.json()
    assert body["created"] == 2 and body["failed"] == 1
    assert body["errors"][0]["error"] == "ingest_failed"
    db = factory()
    try:
        urls = {row[0] for row in db.execute(text("SELECT source_url FROM news")).all()}
        assert urls == {"https://cafef.vn/ok-1.chn", "https://cafef.vn/ok-3.chn"}
        queue_count = db.execute(text("SELECT COUNT(*) FROM news_notify_queue")).scalar()
        assert int(queue_count) == 2
    finally:
        db.close()
    monkeypatch.setattr(news_ingest_module, "ingest_news_item", original)

    # Hàng đợi lỗi ⇒ cả tin lẫn hàng đợi bị rollback (cùng transaction).
    def broken_queue(db, news_id, **kwargs):
        raise RuntimeError("hàng đợi lỗi")

    monkeypatch.setattr(news_ingest_module, "enqueue_news_notify", broken_queue)
    failed = _request(
        client,
        "POST",
        "/api/collector/news",
        {
            "batch_id": "batch-news-queuefail",
            "items": [_news_item("https://cafef.vn/atomic.chn", title="Atomic")],
        },
    )
    assert failed.json()["created"] == 0 and failed.json()["failed"] == 1
    db = factory()
    try:
        exists = db.execute(
            text(
                "SELECT COUNT(*) FROM news "
                "WHERE source_url = 'https://cafef.vn/atomic.chn'"
            )
        ).scalar()
        assert int(exists) == 0
        queue_count = db.execute(text("SELECT COUNT(*) FROM news_notify_queue")).scalar()
        assert int(queue_count) == 2
    finally:
        db.close()


def test_prices_ingest_updates_known_and_skips_unknown(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    _seed_stocks(factory)

    payload = {
        "batch_id": "batch-price-01",
        "prices": [
            {
                "symbol": "fpt",
                "reference_price": 47500,
                "current_price": 47050,
                "change_percent": -1.05,
            },
            {"symbol": "VNM", "current_price": 60000},
            {"symbol": "ZZZ", "current_price": 1000},
        ],
    }
    response = _request(client, "POST", "/api/collector/prices", payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["received"] == 3 and body["updated"] == 2
    assert body["skipped"] == 1 and body["unknown_symbols"] == ["ZZZ"]
    assert body["failed"] == 0

    db = factory()
    try:
        fpt = db.execute(
            text(
                "SELECT reference_price, current_price, change_percent "
                "FROM stocks WHERE symbol = 'FPT'"
            )
        ).mappings().first()
        assert float(fpt["reference_price"]) == 47500
        assert float(fpt["current_price"]) == 47050
        assert abs(float(fpt["change_percent"]) + 1.05) < 1e-6
        vnm = db.execute(
            text("SELECT reference_price, current_price FROM stocks WHERE symbol = 'VNM'")
        ).mappings().first()
        assert vnm["reference_price"] is None and float(vnm["current_price"]) == 60000
    finally:
        db.close()

    # Gửi lại cùng batch ⇒ idempotent (chỉ cập nhật, không tạo bản ghi mới).
    again = _request(client, "POST", "/api/collector/prices", payload).json()
    assert again["updated"] == 2 and again["skipped"] == 1

    # Dữ liệu không hợp lệ / trường lạ ⇒ 422.
    for bad_prices in (
        [{"symbol": "FPT", "current_price": -5}],
        [{"symbol": "FPT"}],
        [{"symbol": "FPT", "current_price": 1, "sql": "DROP TABLE stocks"}],
    ):
        response = _request(
            client,
            "POST",
            "/api/collector/prices",
            {"batch_id": "batch-price-bad", "prices": bad_prices},
        )
        assert response.status_code == 422


def test_collector_modules_never_execute_shell_or_accept_sql():
    from pathlib import Path

    base = Path(__file__).resolve().parents[1]
    sources = [
        (base / "app" / "api" / "v1" / "endpoints" / "collector.py").read_text(encoding="utf-8"),
        (base / "app" / "services" / "collector_service.py").read_text(encoding="utf-8"),
        (base / "app" / "services" / "collector_auth.py").read_text(encoding="utf-8"),
        (base / "app" / "schemas" / "collector.py").read_text(encoding="utf-8"),
    ]
    combined = "\n".join(sources)
    for forbidden in (
        "subprocess",
        "os.system",
        "os.popen",
        "shell=True",
        "eval(",
        "exec(",
        "DROP TABLE",
        "DELETE FROM users",
    ):
        assert forbidden not in combined, forbidden
    # Schema chặn trường lạ ⇒ không có đường truyền SQL/shell từ API.
    assert 'extra="forbid"' in combined
