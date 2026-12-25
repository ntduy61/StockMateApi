"""Kiểm thử Data Sync Management (ADMIN05B) — offline SQLite + provider giả.

Bao phủ: tạo job 1 mã / nhiều mã / theo sàn / toàn thị trường, chặn job trùng,
2 worker không claim cùng job, theo dõi tiến độ, retry mã thất bại, hủy job,
worker/API restart, worker mất heartbeat, scheduler tạo job đúng lịch & không
trùng, provider timeout/lỗi/fallback, không ghi đè dữ liệu hợp lệ, phân quyền
admin, chất lượng dữ liệu + resync, nguồn dữ liệu (chống SSRF), quản lý worker.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.core.security import create_access_token, password_hash
from app.models.models import User
from app.services import data_sources, sync_engine, sync_jobs, sync_scheduler, sync_workers
from app.services import data_sync_catalog as catalog
from app.services.data_providers import ItemOutcome, register_provider, reset_registry
from app.services.data_providers.base import BaseDataProvider
from app.services.session_service import create_session

PWD = "UserSecret123!"


class FakeProvider(BaseDataProvider):
    def __init__(self, code: str, capabilities: tuple[str, ...], handler=None, test_ok: bool = True):
        self.code = code
        self.capabilities = capabilities
        self.calls: list[tuple[str, str]] = []
        self._handler = handler
        self.test_ok = test_ok

    def sync_symbol(self, db, *, job_type, symbol, options=None):
        self.calls.append((job_type, symbol))
        if self._handler is not None:
            return self._handler(job_type, symbol)
        return ItemOutcome(status="success", records_updated=1, source_code=self.code)

    def sync_dataset(self, db, *, job_type, options=None, progress=None, should_cancel=None):
        self.calls.append((job_type, "dataset"))
        if self._handler is not None:
            return self._handler(job_type, "dataset")
        return ItemOutcome(status="success", records_updated=2, source_code=self.code)

    def test_connection(self, db):
        return self.test_ok, None if self.test_ok else "fake connection refused"


@pytest.fixture(autouse=True)
def _reset_provider_registry():
    reset_registry()
    yield
    reset_registry()


def _headers_for(factory, username: str, *, role: str = "admin") -> dict[str, str]:
    db = factory()
    try:
        row = db.execute(text("SELECT id FROM users WHERE username = :u"), {"u": username}).first()
        if row is None:
            db.execute(
                text(
                    "INSERT INTO users (username, email, password_hash, full_name, role, is_active) "
                    "VALUES (:u, :e, :p, :u, :r, 1)"
                ),
                {
                    "u": username,
                    "e": f"{username}@example.com",
                    "p": password_hash.hash(PWD),
                    "r": role,
                },
            )
            db.commit()
            row = db.execute(
                text("SELECT id FROM users WHERE username = :u"), {"u": username}
            ).first()
        user = db.get(User, int(row[0]))
        session, _raw = create_session(
            db, user, device_name="Test", user_agent="pytest", ip_address="127.0.0.1"
        )
        token = create_access_token(user, session_id=int(session.id))
        return {"Authorization": f"Bearer {token}"}
    finally:
        db.close()


def _seed_stocks(factory, rows=(("FPT", "HOSE"), ("VNM", "HOSE"), ("MWG", "HNX"))) -> None:
    db = factory()
    try:
        for symbol, exchange in rows:
            db.execute(
                text(
                    "INSERT OR IGNORE INTO stocks (symbol, name, exchange, current_price, "
                    "reference_price, description, website, price_updated_at, price_fetched_at, updated_at) "
                    "VALUES (:s, :s, :ex, NULL, NULL, :desc, :web, NULL, NULL, :now)"
                ),
                {
                    "s": symbol,
                    "ex": exchange,
                    "desc": f"Mô tả {symbol}",
                    "web": f"https://{symbol.lower()}.example.com",
                    "now": "2026-12-19 00:00:00",
                },
            )
        db.commit()
    finally:
        db.close()


def _create_job(client, headers, body):
    return client.post("/api/admin/data-sync/jobs", json=body, headers=headers)


def _register_default_fake(handler=None) -> FakeProvider:
    provider = FakeProvider("cafef", ("prices", "company_profile"), handler=handler)
    register_provider(provider)
    return provider

def test_data_sync_endpoints_require_admin(api_client):
    client, factory = api_client
    anonymous_gets = (
        "/api/admin/data-sync/dashboard",
        "/api/admin/data-sync/job-types",
        "/api/admin/data-sync/jobs",
        "/api/admin/data-sync/schedules",
        "/api/admin/data-sync/workers",
        "/api/admin/data-sources",
        "/api/admin/data-quality",
    )
    for path in anonymous_gets:
        assert client.get(path).status_code == 401, path
    user_headers = _headers_for(factory, "normal_ds_user", role="user")
    for path in anonymous_gets:
        assert client.get(path, headers=user_headers).status_code == 403, path
    assert (
        client.post(
            "/api/admin/data-sync/jobs",
            json={"job_type": "prices", "scope": {"type": "all"}},
            headers=user_headers,
        ).status_code
        == 403
    )
    assert client.post("/api/admin/data-quality/check", headers=user_headers).status_code == 403
    admin_headers = _headers_for(factory, "adm_ds")
    assert client.get("/api/admin/data-sync/dashboard", headers=admin_headers).status_code == 200


def test_manual_sync_creation_validation_and_duplicate_block(api_client):
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory, "adm_ds")

    one = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbol", "symbols": ["fpt"]}},
    )
    assert one.status_code == 200, one.text
    job = one.json()
    assert job["status"] == "PENDING" and job["total_items"] == 1
    assert job["scope_value"] == "FPT" and job["source_code"] == "cafef"
    assert job["item_counts"]["PENDING"] == 1

    duplicate = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    assert duplicate.status_code == 409, duplicate.text
    assert "cùng loại" in duplicate.json()["detail"]

    many = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbols", "symbols": ["FPT", "VNM", "fpt"]}},
    )
    # ADMIN05C: job trùng một phần phạm vi (FPT đang trong job #1) ⇒ 409.
    assert many.status_code == 409, many.text
    assert "trùng phạm vi" in many.json()["detail"]

    exchange = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "exchange", "exchange": "HNX"}},
    )
    assert exchange.status_code == 200, exchange.text
    assert exchange.json()["scope_value"] == "HNX" and exchange.json()["total_items"] == 1

    # Kết thúc 2 job đang chờ để kiểm tra tiếp việc đồng bộ toàn thị trường.
    not_confirmed = _create_job(client, headers, {"job_type": "prices", "scope": {"type": "all"}})
    assert not_confirmed.status_code == 422
    assert "xác nhận" in not_confirmed.json()["detail"].lower()
    db = factory()
    try:
        for job in sync_jobs.list_jobs(db, status="PENDING")["items"]:
            sync_jobs.finish_job(db, job_id=int(job["id"]), status="CANCELLED")
    finally:
        db.close()
    confirmed = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "all"}, "confirm_all": True},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["total_items"] == 3

    assert _create_job(
        client,
        headers,
        {"job_type": "foreign_trading", "scope": {"type": "all"}, "confirm_all": True},
    ).status_code == 422
    assert _create_job(
        client,
        headers,
        {"job_type": "financial_indicators", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    ).status_code == 422
    assert _create_job(
        client,
        headers,
        {"job_type": "company_profile", "scope": {"type": "symbol", "symbols": ["NOPE"]}},
    ).status_code == 422
    assert _create_job(
        client,
        headers,
        {
            "job_type": "company_profile",
            "scope": {"type": "symbol", "symbols": ["FPT"]},
            "options": {"only_new": True, "force_resync": True},
        },
    ).status_code == 422
    assert _create_job(
        client,
        headers,
        {
            "job_type": "company_profile",
            "scope": {"type": "symbol", "symbols": ["FPT"]},
            "options": {"delay_ms": 99999},
        },
    ).status_code == 422
    assert _create_job(
        client,
        headers,
        {
            "job_type": "company_profile",
            "scope": {"type": "symbol", "symbols": ["FPT"]},
            "options": {"from_date": "2026-01-01"},
        },
    ).status_code == 422
    assert _create_job(
        client,
        headers,
        {
            "job_type": "company_profile",
            "scope": {"type": "symbol", "symbols": ["FPT"]},
            "command": "rm -rf /",
        },
    ).status_code == 422

    catalog_resp = client.get("/api/admin/data-sync/job-types", headers=headers)
    assert catalog_resp.status_code == 200
    body = catalog_resp.json()
    assert len(body["job_types"]) == 17
    assert body["supported_count"] == 9 and body["unsupported_count"] == 8
    unsupported = [item for item in body["job_types"] if not item["supported"]]
    assert all(item["reason"] for item in unsupported)

def test_worker_executes_job_progress_retry_failed_and_cancel(api_client):
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory, "adm_ds")

    def handler(job_type, symbol):
        if symbol == "VNM":
            return ItemOutcome(status="failed", message="Nguồn lỗi thử", source_code="cafef")
        return ItemOutcome(status="success", records_updated=1, source_code="cafef")

    provider = _register_default_fake(handler)
    created = _create_job(
        client,
        headers,
        {
            "job_type": "prices",
            "scope": {"type": "symbols", "symbols": ["FPT", "VNM", "MWG"]},
            "options": {"retries": 0, "delay_ms": 0},
        },
    )
    assert created.status_code == 200, created.text
    job_id = created.json()["id"]

    db = factory()
    try:
        first_claim = sync_jobs.claim_job(db, worker_id="worker-a", lease_seconds=120, max_concurrent=2)
        second_claim = sync_jobs.claim_job(db, worker_id="worker-b", lease_seconds=120, max_concurrent=2)
    finally:
        db.close()
    assert first_claim is not None and first_claim["job_id"] == job_id
    assert second_claim is None

    final_status = sync_engine.execute_job(
        factory, job_id, "worker-a", first_claim["lease_token"], sleep_fn=lambda _s: None
    )
    assert final_status == "PARTIAL_SUCCESS"
    detail = client.get(f"/api/admin/data-sync/jobs/{job_id}", headers=headers).json()
    assert detail["processed_items"] == 3 and detail["success_items"] == 2
    assert detail["failed_items"] == 1 and detail["progress_percent"] == 100.0
    assert len(detail["failed_items_sample"]) == 1
    items = client.get(
        f"/api/admin/data-sync/jobs/{job_id}/items?status=FAILED", headers=headers
    ).json()
    assert items["total"] == 1 and items["items"][0]["symbol"] == "VNM"
    assert items["items"][0]["source_code"] == "cafef"
    assert items["items"][0]["attempts"] == 1
    logs = client.get(f"/api/admin/data-sync/jobs/{job_id}/logs", headers=headers).json()
    assert any("VNM" in log["message"] for log in logs["logs"])
    assert len(provider.calls) == 3

    provider._handler = lambda job_type, symbol: ItemOutcome(
        status="success", records_updated=1, source_code="cafef"
    )
    retry_failed = client.post(
        f"/api/admin/data-sync/jobs/{job_id}/retry-failed", headers=headers
    )
    assert retry_failed.status_code == 200, retry_failed.text
    retry_job = retry_failed.json()["job"]
    assert retry_job["total_items"] == 1 and retry_job["parent_job_id"] == job_id
    db = factory()
    try:
        claim = sync_jobs.claim_job(db, worker_id="worker-a", lease_seconds=120)
    finally:
        db.close()
    assert claim is not None and claim["job_id"] == retry_job["id"]
    assert (
        sync_engine.execute_job(
            factory, claim["job_id"], "worker-a", claim["lease_token"], sleep_fn=lambda _s: None
        )
        == "SUCCESS"
    )

    cancel_created = _create_job(
        client,
        headers,
        {
            "job_type": "company_profile",
            "scope": {"type": "symbols", "symbols": ["FPT", "VNM"]},
            "options": {"retries": 0, "delay_ms": 0},
        },
    )
    cancel_job_id = cancel_created.json()["id"]
    db = factory()
    try:
        claim2 = sync_jobs.claim_job(db, worker_id="worker-a", lease_seconds=120)
    finally:
        db.close()
    assert claim2 is not None and claim2["job_id"] == cancel_job_id
    cancel_resp = client.post(
        f"/api/admin/data-sync/jobs/{cancel_job_id}/cancel", headers=headers
    )
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert cancel_resp.json()["status"] == "CANCEL_REQUESTED"
    status_after = sync_engine.execute_job(
        factory, cancel_job_id, "worker-a", claim2["lease_token"], sleep_fn=lambda _s: None
    )
    assert status_after == "CANCELLED"
    cancelled_detail = client.get(
        f"/api/admin/data-sync/jobs/{cancel_job_id}", headers=headers
    ).json()
    assert cancelled_detail["item_counts"]["CANCELLED"] == 2

    pending_created = _create_job(
        client,
        headers,
        {"job_type": "company_profile", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    pending_id = pending_created.json()["id"]
    pending_cancel = client.post(
        f"/api/admin/data-sync/jobs/{pending_id}/cancel", headers=headers
    )
    assert pending_cancel.status_code == 200
    assert pending_cancel.json()["status"] == "CANCELLED"

def test_worker_restart_recovery_and_interrupted(api_client):
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory, "adm_ds")
    _register_default_fake()
    created = _create_job(
        client,
        headers,
        {
            "job_type": "prices",
            "scope": {"type": "symbols", "symbols": ["FPT", "VNM"]},
            "options": {"retries": 0, "delay_ms": 0},
        },
    )
    job_id = created.json()["id"]
    crashed_at = datetime(2026, 1, 1, 0, 0, 0)
    later = datetime(2026, 1, 1, 1, 0, 0)

    db = factory()
    try:
        sync_workers.register_worker(db, worker_id="worker-dead", version="test")
        claim = sync_jobs.claim_job(
            db, worker_id="worker-dead", lease_seconds=60, now=crashed_at
        )
        assert claim is not None and claim["job_id"] == job_id
        actions = sync_jobs.recover_stale_jobs(db, now=later, heartbeat_timeout=60)
        assert actions == [{"job_id": job_id, "action": "requeued"}]
        job = sync_jobs.get_job_detail(db, job_id)
        assert job["status"] == "PENDING" and job["retry_count"] == 1
        workers = sync_workers.list_workers(db, now=later)
        assert workers["workers"][0]["status"] == "OFFLINE"
        claim2 = sync_jobs.claim_job(
            db, worker_id="worker-new", lease_seconds=60, now=later
        )
        assert claim2 is not None and claim2["job_id"] == job_id
    finally:
        db.close()
    assert (
        sync_engine.execute_job(
            factory, job_id, "worker-new", claim2["lease_token"], sleep_fn=lambda _s: None
        )
        == "SUCCESS"
    )

    # Quá số lần phục hồi ⇒ INTERRUPTED (không chạy lại vô hạn).
    created2 = _create_job(
        client,
        headers,
        {"job_type": "company_profile", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    job2_id = created2.json()["id"]
    db = factory()
    try:
        db.execute(
            text("UPDATE sync_jobs SET max_retries = 0 WHERE id = :id"), {"id": job2_id}
        )
        db.commit()
        claim3 = sync_jobs.claim_job(
            db, worker_id="worker-dead-2", lease_seconds=60, now=crashed_at
        )
        assert claim3 is not None and claim3["job_id"] == job2_id
        actions2 = sync_jobs.recover_stale_jobs(db, now=later, heartbeat_timeout=60)
        assert {"job_id": job2_id, "action": "interrupted"} in actions2
        detail2 = sync_jobs.get_job_detail(db, job2_id)
        assert detail2["status"] == "INTERRUPTED"
        assert detail2["item_counts"]["CANCELLED"] == 1
    finally:
        db.close()

    # Job kết thúc ⇒ dedupe key nhả; có thể tạo lại cùng phạm vi.
    again = _create_job(
        client,
        headers,
        {"job_type": "company_profile", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    assert again.status_code == 200, again.text


def test_scheduler_creates_job_once_and_validates_cron(api_client):
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory, "adm_ds")

    def schedule_body(cron: str) -> dict:
        return {
            "name": "Giá FPT mỗi 5 phút",
            "job_type": "prices",
            "scope": {"type": "symbol", "symbols": ["FPT"]},
            "cron_expression": cron,
            "options": {"only_new": True, "retries": 0, "delay_ms": 0},
        }

    assert (
        client.post(
            "/api/admin/data-sync/schedules", json=schedule_body("61 * * * *"), headers=headers
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/admin/data-sync/schedules", json=schedule_body("* * * * *"), headers=headers
        ).status_code
        == 422
    )
    created = client.post(
        "/api/admin/data-sync/schedules", json=schedule_body("*/5 * * * *"), headers=headers
    )
    assert created.status_code == 200, created.text
    schedule = created.json()["schedule"]
    assert schedule["enabled"] is True and schedule["timezone"] == "Asia/Ho_Chi_Minh"
    assert schedule["next_run_at"] is not None
    schedule_id = schedule["id"]

    due_time = datetime(2026, 12, 19, 3, 0, 0)
    db = factory()
    try:
        db.execute(
            text(
                "UPDATE sync_schedules SET next_run_at = :due WHERE id = :id"
            ),
            {"due": datetime(2026, 12, 19, 2, 55, 0), "id": schedule_id},
        )
        db.commit()
        results = sync_scheduler.run_due_schedules(db, now=due_time)
        assert len(results) == 1 and results[0]["status"] == "CREATED"
        # Gọi lại cùng thời điểm ⇒ không tạo trùng.
        assert sync_scheduler.run_due_schedules(db, now=due_time) == []
        jobs_count = db.execute(text("SELECT COUNT(*) FROM sync_jobs")).scalar()
        assert int(jobs_count) == 1
    finally:
        db.close()

    conflict = client.post(f"/api/admin/data-sync/schedules/{schedule_id}/run", headers=headers)
    assert conflict.status_code == 409

    toggled = client.post(f"/api/admin/data-sync/schedules/{schedule_id}/toggle", headers=headers)
    assert toggled.status_code == 200
    assert toggled.json()["schedule"]["enabled"] is False
    listing = client.get("/api/admin/data-sync/schedules", headers=headers).json()
    assert listing["total"] == 1 and listing["enabled"] == 0

    # Cron tính theo Asia/Ho_Chi_Minh (+07) — 17/12/2026 là Thứ Năm.
    zone = sync_scheduler.resolve_timezone("Asia/Ho_Chi_Minh")
    base = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
    upcoming = sync_scheduler.next_run("0 9 * * *", base, zone)
    assert upcoming.hour == 9 and upcoming.utcoffset() == timedelta(hours=7)
    assert upcoming.astimezone(timezone.utc).hour == 2
    assert sync_scheduler.cron_matches("0 9 * * 1-5", upcoming) is True
    assert sync_scheduler.cron_matches("0 9 * * 0,6", upcoming) is False

def test_provider_fallback_and_no_overwrite_with_bad_data(api_client, monkeypatch):
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory, "adm_ds")

    primary = FakeProvider(
        "cafef",
        ("prices",),
        handler=lambda jt, s: ItemOutcome(
            status="failed",
            message="Nguồn chính timeout",
            error_detail="TimeoutError",
            source_code="cafef",
        ),
    )
    fallback = FakeProvider("vnstock", ("stock_list", "price_history", "valuation", "prices"))
    register_provider(primary)
    register_provider(fallback)
    monkeypatch.setitem(
        catalog.PROVIDER_DEFINITIONS["vnstock"],
        "capabilities",
        tuple(catalog.PROVIDER_DEFINITIONS["vnstock"]["capabilities"]) + ("prices",),
    )
    db = factory()
    try:
        data_sources.ensure_seeded(db)
        vnstock_id = int(
            db.execute(text("SELECT id FROM data_sources WHERE code = 'vnstock'")).scalar()
        )
        db.execute(
            text(
                "UPDATE data_source_priorities SET priority = 50, is_fallback = 1, enabled = 1 "
                "WHERE capability = 'prices' AND source_id = :sid"
            ),
            {"sid": vnstock_id},
        )
        db.commit()
        chain = data_sources.resolve_source_chain(db, "prices", "cafef")
        assert chain == ["cafef", "vnstock"]
    finally:
        db.close()

    created = _create_job(
        client,
        headers,
        {
            "job_type": "prices",
            "scope": {"type": "symbol", "symbols": ["FPT"]},
            "options": {"retries": 1, "delay_ms": 0},
        },
    )
    assert created.status_code == 200, created.text
    job_id = created.json()["id"]
    db = factory()
    try:
        claim = sync_jobs.claim_job(db, worker_id="worker-fb", lease_seconds=60)
    finally:
        db.close()
    assert (
        sync_engine.execute_job(
            factory, job_id, "worker-fb", claim["lease_token"], sleep_fn=lambda _s: None
        )
        == "SUCCESS"
    )
    item = client.get(f"/api/admin/data-sync/jobs/{job_id}/items", headers=headers).json()["items"][0]
    assert item["status"] == "SUCCESS" and item["source_code"] == "vnstock"
    assert item["attempts"] == 3  # 2 lần nguồn chính (retry) + 1 lần nguồn dự phòng
    assert len(primary.calls) == 2 and len(fallback.calls) == 1
    logs = client.get(f"/api/admin/data-sync/jobs/{job_id}/logs", headers=headers).json()["logs"]
    assert any("dự phòng" in entry["message"] for entry in logs)

    # Nguồn thật CafeF trả dữ liệu lỗi/null ⇒ KHÔNG ghi đè dữ liệu hợp lệ.
    reset_registry()
    import app.scripts.sync_prices_stocks as prices_script
    from app.services.data_providers.cafef import CafefProvider

    db = factory()
    try:
        db.execute(
            text(
                "UPDATE stocks SET current_price = 50000, reference_price = 49000, "
                "change_percent = 2.0, price_updated_at = NULL WHERE symbol = 'FPT'"
            )
        )
        db.commit()
    finally:
        db.close()
    monkeypatch.setattr(
        prices_script,
        "get_Company_Realtime_Price",
        lambda symbol: {"Gia": None, "GiaThamChieu": 50.0},
    )
    provider = CafefProvider()
    db = factory()
    try:
        skipped = provider.sync_symbol(db, job_type="prices", symbol="FPT", options={"only_new": True})
    finally:
        db.close()
    assert skipped.status == "skipped"
    db = factory()
    try:
        price = db.execute(text("SELECT current_price FROM stocks WHERE symbol = 'FPT'")).scalar()
    finally:
        db.close()
    assert float(price) == 50000.0

    # Giá hợp lệ được chuẩn hoá về VNĐ và ghi nhận đúng.
    monkeypatch.setattr(
        prices_script,
        "get_Company_Realtime_Price",
        lambda symbol: {"Gia": 55.5, "GiaThamChieu": 54.0},
    )
    db = factory()
    try:
        outcome = provider.sync_symbol(
            db, job_type="prices", symbol="FPT", options={"only_new": False}
        )
        row = db.execute(
            text("SELECT current_price, reference_price, change_percent FROM stocks WHERE symbol = 'FPT'")
        ).mappings().first()
    finally:
        db.close()
    assert outcome.status == "success" and outcome.records_updated == 1
    assert float(row["current_price"]) == 55500.0
    assert float(row["reference_price"]) == 54000.0

    # Hồ sơ doanh nghiệp: chỉ cập nhật trường có dữ liệu (không ghi đè bằng rỗng).
    import app.scripts.sync_info_stocks as info_script

    monkeypatch.setattr(info_script, "get_company_info", lambda symbol: {"web": None, "intro": None, "logo": None})
    db = factory()
    try:
        profile = provider.sync_symbol(
            db, job_type="company_profile", symbol="FPT", options={}
        )
    finally:
        db.close()
    assert profile.status == "skipped"

def test_data_quality_check_idempotent_and_resync(api_client):
    client, factory = api_client
    headers = _headers_for(factory, "adm_ds")
    _seed_stocks(factory)
    db = factory()
    try:
        db.execute(
            text(
                "UPDATE stocks SET current_price = 50000, price_updated_at = '2020-01-01 00:00:00', "
                "price_fetched_at = NULL WHERE symbol = 'FPT'"
            )
        )
        db.execute(
            text(
                "UPDATE stocks SET current_price = 5, price_updated_at = '2026-12-18 00:00:00', "
                "price_fetched_at = '2026-12-18 00:00:00' WHERE symbol = 'MWG'"
            )
        )
        db.execute(
            text(
                "UPDATE stocks SET current_price = NULL, price_updated_at = NULL WHERE symbol = 'VNM'"
            )
        )
        db.commit()
    finally:
        db.close()

    first = client.post("/api/admin/data-quality/check", headers=headers)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["total_found"] > 0
    codes = {item["code"]: item for item in body["checks"]}
    assert codes["missing_price"]["found"] == 1  # VNM
    assert codes["stale_price"]["found"] >= 1  # FPT
    assert codes["unit_mismatch"]["found"] == 1  # MWG

    listing = client.get("/api/admin/data-quality?status=OPEN", headers=headers)
    assert listing.status_code == 200, listing.text
    data = listing.json()
    assert data["total"] > 0 and data["summary"]["total_open"] == data["total"]
    symbols = {item["symbol"] for item in data["items"]}
    assert {"FPT", "VNM", "MWG"} <= symbols

    second = client.post("/api/admin/data-quality/check", headers=headers)
    assert second.status_code == 200
    assert second.json()["total_found"] == body["total_found"]
    db = factory()
    try:
        total_rows = int(db.execute(text("SELECT COUNT(*) FROM data_quality_issues")).scalar())
    finally:
        db.close()
    assert total_rows == body["total_found"]

    db = factory()
    try:
        db.execute(
            text(
                "UPDATE stocks SET current_price = 15000, price_updated_at = '2026-12-19 00:00:00', "
                "price_fetched_at = '2026-12-19 00:00:00' WHERE symbol = 'MWG'"
            )
        )
        db.commit()
    finally:
        db.close()
    third = client.post("/api/admin/data-quality/check", headers=headers)
    assert third.status_code == 200
    checks = {item["code"]: item for item in third.json()["checks"]}
    assert checks["unit_mismatch"]["resolved"] == 1

    open_issues = client.get(
        "/api/admin/data-quality?status=OPEN&check_code=missing_price", headers=headers
    ).json()["items"]
    assert len(open_issues) == 1 and open_issues[0]["symbol"] == "VNM"
    resync = client.post(
        "/api/admin/data-quality/resync",
        json={"issue_ids": [open_issues[0]["id"]]},
        headers=headers,
    )
    assert resync.status_code == 200, resync.text
    payload = resync.json()
    assert payload["jobs_created"] == 1
    job = payload["jobs"][0]
    assert job["job_type"] == "prices" and job["scope_value"] == "VNM"
    assert job["params"]["force_resync"] is True

def test_data_sources_config_test_toggle_and_no_ssrf(api_client):
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory, "adm_ds")
    fake = FakeProvider("cafef", ("prices", "company_profile"), test_ok=True)
    register_provider(fake)

    listing = client.get("/api/admin/data-sources", headers=headers)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    by_code = {item["code"]: item for item in body["sources"]}
    assert set(by_code) >= {"cafef", "vnstock", "vietstock", "vndirect", "ssi", "tcbs", "hose", "hnx"}
    assert by_code["cafef"]["status"] == "ACTIVE" and by_code["cafef"]["enabled"] is True
    assert by_code["vietstock"]["status"] == "NOT_IMPLEMENTED"
    assert by_code["vietstock"]["enabled"] is False
    assert "prices" in {cap["capability"] for cap in by_code["cafef"]["capabilities"]}
    cafef_id = by_code["cafef"]["id"]

    updated = client.put(
        f"/api/admin/data-sources/{cafef_id}",
        json={"timeout_seconds": 20, "retry_count": 1, "delay_ms": 300, "priority": 15},
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["timeout_seconds"] == 20 and updated.json()["retry_count"] == 1

    injected = client.put(
        f"/api/admin/data-sources/{cafef_id}",
        json={"url": "http://169.254.169.254/latest/meta-data"},
        headers=headers,
    )
    assert injected.status_code == 422

    tested = client.post(f"/api/admin/data-sources/{cafef_id}/test", headers=headers)
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is True and tested.json()["status"] == "OK"
    assert tested.json()["source"]["last_test_status"] == "OK"
    assert tested.json()["source"]["response_time_ms"] is not None

    vietstock_id = by_code["vietstock"]["id"]
    assert client.post(f"/api/admin/data-sources/{vietstock_id}/test", headers=headers).status_code == 422
    assert client.post(f"/api/admin/data-sources/{vietstock_id}/toggle", headers=headers).status_code == 422

    toggled = client.post(f"/api/admin/data-sources/{cafef_id}/toggle", headers=headers)
    assert toggled.status_code == 200 and toggled.json()["source"]["enabled"] is False
    blocked = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    assert blocked.status_code == 422
    restored = client.post(f"/api/admin/data-sources/{cafef_id}/toggle", headers=headers)
    assert restored.status_code == 200 and restored.json()["source"]["enabled"] is True

    ok_priority = client.post(
        "/api/admin/data-sources/priorities",
        json={"capability": "prices", "source_code": "cafef", "priority": 5, "is_fallback": False},
        headers=headers,
    )
    assert ok_priority.status_code == 200, ok_priority.text
    bad_priority = client.post(
        "/api/admin/data-sources/priorities",
        json={"capability": "prices", "source_code": "vietstock", "priority": 5, "is_fallback": True},
        headers=headers,
    )
    assert bad_priority.status_code == 422

def test_worker_management_heartbeat_timeout_and_toggle(api_client):
    client, factory = api_client
    headers = _headers_for(factory, "adm_ds")
    db = factory()
    try:
        sync_workers.register_worker(
            db, worker_id="vps-main-1", version="test", capabilities=["prices"]
        )
        workers = sync_workers.list_workers(db)
        assert workers["total"] == 1 and workers["online"] == 1
        worker_pk = workers["workers"][0]["id"]
    finally:
        db.close()

    listing = client.get("/api/admin/data-sync/workers", headers=headers)
    assert listing.status_code == 200, listing.text
    item = listing.json()["workers"][0]
    assert item["worker_id"] == "vps-main-1" and item["status"] == "IDLE"
    assert item["capabilities"] == ["prices"]

    detail = client.get("/api/admin/data-sync/workers/vps-main-1", headers=headers)
    assert detail.status_code == 200 and detail.json()["worker_id"] == "vps-main-1"

    toggled = client.post(f"/api/admin/data-sync/workers/{worker_pk}/toggle", headers=headers)
    assert toggled.status_code == 200
    assert toggled.json()["worker"]["status"] == "DISABLED"
    db = factory()
    try:
        heartbeat = sync_workers.worker_heartbeat(db, worker_id="vps-main-1")
        assert heartbeat is not None and heartbeat["enabled"] is False
    finally:
        db.close()

    from app.scripts.sync_worker import run_worker

    stats = run_worker(
        worker_id="vps-main-1",
        once=True,
        session_factory=factory,
        sleep_fn=lambda _s: None,
        scheduler=False,
        register=False,
    )
    assert stats["exit_reason"] == "disabled" and stats["jobs_run"] == 0

    client.post(f"/api/admin/data-sync/workers/{worker_pk}/toggle", headers=headers)
    db = factory()
    try:
        db.execute(
            text(
                "UPDATE sync_workers SET last_heartbeat_at = '2020-01-01 00:00:00', "
                "status = 'IDLE' WHERE worker_id = 'vps-main-1'"
            )
        )
        db.commit()
    finally:
        db.close()
    after = client.get("/api/admin/data-sync/workers", headers=headers).json()
    assert after["workers"][0]["status"] == "OFFLINE" and after["online"] == 0


def test_dashboard_history_filters_worker_run_and_log_redaction(api_client):
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory, "adm_ds")
    _register_default_fake()
    first = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    ).json()
    second = _create_job(
        client,
        headers,
        {"job_type": "company_profile", "scope": {"type": "symbol", "symbols": ["VNM"]}},
    ).json()

    dashboard = client.get("/api/admin/data-sync/dashboard", headers=headers)
    assert dashboard.status_code == 200, dashboard.text
    body = dashboard.json()
    assert body["counts"]["total"] == 2 and body["counts"]["pending"] == 2
    assert body["last_sync_at"] is not None
    assert body["data_sources"]["active"] >= 2
    assert "workers" in body and "stale_data" in body and "warnings" in body
    assert any(item["id"] == first["id"] for item in body["active_jobs"])

    filtered = client.get(
        "/api/admin/data-sync/jobs?job_type=prices&symbol=FPT&status=PENDING&search=adm_ds",
        headers=headers,
    )
    assert filtered.status_code == 200
    result = filtered.json()
    assert result["total"] == 1 and result["items"][0]["id"] == first["id"]
    by_symbol = client.get("/api/admin/data-sync/jobs?symbol=VNM", headers=headers).json()
    assert by_symbol["total"] == 1 and by_symbol["items"][0]["id"] == second["id"]
    paged = client.get("/api/admin/data-sync/jobs?page=1&page_size=1", headers=headers).json()
    assert paged["total"] == 2 and len(paged["items"]) == 1 and paged["total_pages"] == 2

    # Một lượt worker thật (1 lần) xử lý tuần tự 2 job đang chờ.
    from app.scripts.sync_worker import run_worker

    stats = run_worker(
        worker_id="vps-main-worker",
        once=True,
        session_factory=factory,
        sleep_fn=lambda _s: None,
        scheduler=False,
    )
    assert stats["jobs_run"] == 1 and stats["jobs_succeeded"] == 1
    stats2 = run_worker(
        worker_id="vps-main-worker",
        once=True,
        session_factory=factory,
        sleep_fn=lambda _s: None,
        scheduler=False,
    )
    assert stats2["jobs_run"] == 1
    dashboard_after = client.get("/api/admin/data-sync/dashboard", headers=headers).json()
    assert dashboard_after["counts"]["success"] == 2
    assert dashboard_after["last_success_at"] is not None
    assert dashboard_after["avg_duration_seconds"] is not None
    assert dashboard_after["workers"]["total"] == 1

    db = factory()
    try:
        sync_jobs.log_job(
            db,
            first["id"],
            "WARNING",
            "Gọi nguồn thất bại password=abc123 token=secretvalue Authorization: Bearer xyz.abc",
        )
    finally:
        db.close()
    logs = client.get(f"/api/admin/data-sync/jobs/{first['id']}/logs", headers=headers).json()["logs"]
    message = " ".join(entry["message"] for entry in logs)
    assert "abc123" not in message and "secretvalue" not in message and "xyz.abc" not in message

    db = factory()
    try:
        actions = [
            str(row[0])
            for row in db.execute(text("SELECT action FROM admin_audit_logs ORDER BY id")).all()
        ]
    finally:
        db.close()
    assert "sync.job.create" in actions
