"""ADMIN05C — kiểm thử hợp nhất đồng bộ & sửa job engine (offline SQLite).

Bao phủ: chống trùng phạm vi một phần, fencing lease token (worker cũ không ghi
đè), hủy/timeout hợp tác giữa dataset dài, gia hạn lease qua checkpoint, retry
chỉ mã lỗi, force_resync/only_new theo loại dữ liệu, Remote Worker qua HTTP +
HMAC (register/heartbeat/claim/lease/progress/result, idempotent, stale lease,
capability routing), khóa scheduler thống nhất + cầu nối lịch Collector cũ,
job nền Data Quality Check, lưu tài nguyên worker.
"""

from __future__ import annotations

import json
import secrets
import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from app.core.security import create_access_token, password_hash
from app.models.models import User
from app.services import (
    collector_service,
    sync_control,
    sync_engine,
    sync_hub,
    sync_jobs,
    sync_workers,
)
from app.services import data_sync_catalog as catalog
from app.services.collector_auth import (
    HEADER_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    derive_collector_secret,
    sign_request,
)
from app.services.data_providers import ItemOutcome, register_provider, reset_registry
from app.services.data_providers.base import BaseDataProvider
from app.services.session_service import create_session

PWD = "UserSecret123!"
TEST_MASTER_KEY = "unit-test-only-collector-master-0123456789abcdef"
COLLECTOR_ID = "collector-vps-05c"
OTHER_COLLECTOR = "collector-vps-05c-b"


class FakeProvider(BaseDataProvider):
    """Provider giả: gọi được cả symbol và dataset, có hook theo từng vòng lặp."""

    def __init__(self, code: str, capabilities: tuple[str, ...], handler=None):
        self.code = code
        self.capabilities = capabilities
        self._handler = handler
        self.calls: list[tuple[str, str]] = []

    def sync_symbol(self, db, *, job_type, symbol, options=None):
        self.calls.append((job_type, symbol))
        if self._handler is not None:
            return self._handler(job_type, symbol)
        return ItemOutcome(status="success", records_updated=1, source_code=self.code)

    def sync_dataset(self, db, *, job_type, options=None, progress=None, should_cancel=None):
        self.calls.append((job_type, "dataset"))
        if self._handler is not None:
            return self._handler(job_type, "dataset", should_cancel)
        return ItemOutcome(status="success", records_updated=2, source_code=self.code)


@pytest.fixture(autouse=True)
def _reset_provider_registry():
    reset_registry()
    yield
    reset_registry()


def _headers_for(factory, username: str = "adm_05c", *, role: str = "admin") -> dict[str, str]:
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
                    "reference_price, description, website, price_updated_at, price_fetched_at, "
                    "updated_at) VALUES (:s, :s, :ex, NULL, NULL, :desc, :web, NULL, NULL, :now)"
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


def _seed_credential(factory, collector_id: str = COLLECTOR_ID) -> None:
    db = factory()
    try:
        db.execute(
            text(
                "INSERT OR IGNORE INTO collector_credentials (collector_id, name, is_active) "
                "VALUES (:cid, :name, 1)"
            ),
            {"cid": collector_id, "name": collector_id},
        )
        db.commit()
    finally:
        db.close()


def _enable_collector(env, **overrides):
    values = {
        "COLLECTOR_API_ENABLED": "true",
        "COLLECTOR_MASTER_KEY": TEST_MASTER_KEY,
        "COLLECTOR_RATE_LIMIT_PER_MINUTE": "1000",
    }
    values.update({key: str(value) for key, value in overrides.items()})
    return env(**values)


def _signed_request(
    client,
    method: str,
    path: str,
    payload=None,
    *,
    collector_id: str = COLLECTOR_ID,
):
    """Gửi request đã ký HMAC tới endpoint Collector (không dùng query string)."""
    if payload is None:
        body = b""
    else:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    secret = derive_collector_secret(TEST_MASTER_KEY, collector_id)
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    signature = sign_request(
        secret,
        method=method,
        path=path,
        timestamp=timestamp,
        nonce=nonce,
        body=body,
    )
    headers = {
        HEADER_ID: collector_id,
        HEADER_TIMESTAMP: timestamp,
        HEADER_NONCE: nonce,
        HEADER_SIGNATURE: signature,
        "Content-Type": "application/json",
    }
    return client.request(method, path, content=body or None, headers=headers)


def _create_job(client, headers, body):
    return client.post("/api/admin/data-sync/jobs", json=body, headers=headers)


def _admin(db):
    row = db.execute(text("SELECT id FROM users WHERE username = 'adm_05c'")).first()
    return db.get(User, int(row[0]))


# --------------------------------------------------------------------- TASK 05
def test_overlap_partial_scope_all_vs_symbol_is_blocked(api_client):
    """Job `prices` toàn thị trường và job `prices` 1 mã không được chạy song song."""
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory)

    first = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "all"}, "confirm_all": True},
    )
    assert first.status_code == 200, first.text
    job_all = first.json()

    single = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    assert single.status_code == 409, single.text
    assert "trùng phạm vi" in single.json()["detail"]

    # Đổi chiều: job 1 mã trước, job toàn thị trường sau ⇒ vẫn 409.
    db = factory()
    try:
        sync_jobs.finish_job(db, job_id=int(job_all["id"]), status="CANCELLED")
    finally:
        db.close()
    single_ok = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbol", "symbols": ["VNM"]}},
    )
    assert single_ok.status_code == 200, single_ok.text
    all_again = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "all"}, "confirm_all": True},
    )
    assert all_again.status_code == 409, all_again.text


def test_lease_fencing_old_worker_result_rejected(api_client):
    """Worker cũ gửi kết quả sau khi lease hết hạn & worker mới nhận ⇒ bị chặn."""
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory)
    register_provider(FakeProvider("cafef", ("prices",)))

    created = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbols", "symbols": ["FPT", "VNM"]}},
    )
    assert created.status_code == 200, created.text
    job_id = int(created.json()["id"])

    db = factory()
    try:
        first = sync_jobs.claim_job(db, worker_id="worker-old", lease_seconds=60)
        assert first is not None and first["job_id"] == job_id
        old_token = first["lease_token"]

        # Lease hết hạn (không heartbeat) ⇒ hệ thống phục hồi đưa job về PENDING.
        future = datetime.utcnow() + timedelta(minutes=10)
        actions = sync_jobs.recover_stale_jobs(db, now=future)
        assert any(item["action"] == "requeued" for item in actions)
        second = sync_jobs.claim_job(
            db, worker_id="worker-new", lease_seconds=60, now=future
        )
        assert second is not None and second["job_id"] == job_id
        new_token = second["lease_token"]
        assert new_token != old_token
    finally:
        db.close()

    # Worker cũ vẫn cố ghi kết quả ⇒ không được ghi gì.
    db = factory()
    try:
        items = sync_jobs.list_job_items(db, job_id)["items"]
        item_id = int(items[0]["id"])
        recorded = sync_jobs.record_item_result(
            db,
            job_id=job_id,
            item_id=item_id,
            status="SUCCESS",
            records_updated=5,
            lease_token=old_token,
        )
        assert recorded is False
        finished = sync_jobs.finish_job(
            db, job_id=job_id, status="SUCCESS", lease_token=old_token
        )
        assert finished is None
        detail = sync_jobs.get_job_detail(db, job_id)
        assert detail["status"] == "RUNNING" and detail["worker_id"] == "worker-new"
        assert detail["success_items"] == 0
    finally:
        db.close()

    # Worker mới hoàn tất bình thường.
    final = sync_engine.execute_job(
        factory,
        job_id,
        "worker-new",
        new_token,
        sleep_fn=lambda _s: None,
        now_fn=lambda: future + timedelta(seconds=5),
    )
    assert final == "SUCCESS"


def test_dataset_cooperative_cancel_stops_mid_run(api_client):
    """Hủy giữa dataset dài có hiệu lực ngay tại checkpoint (không chạy hết)."""
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory)
    state = {"job_id": None, "iterations": 0}

    def handler(job_type, key, should_cancel):
        for _ in range(50):
            state["iterations"] += 1
            if state["iterations"] == 3:
                db = factory()
                try:
                    sync_jobs.cancel_job(db, admin=_admin(db), job_id=int(state["job_id"]))
                finally:
                    db.close()
            if should_cancel is not None:
                should_cancel()
        return ItemOutcome(status="success", records_updated=1, source_code="cafef")

    register_provider(FakeProvider("cafef", ("news",), handler=handler))
    created = _create_job(
        client,
        headers,
        {"job_type": "news", "scope": {"type": "all"}, "confirm_all": True},
    )
    assert created.status_code == 200, created.text
    job_id = int(created.json()["id"])
    state["job_id"] = job_id

    db = factory()
    try:
        claim = sync_jobs.claim_job(db, worker_id="worker-cancel", lease_seconds=120)
    finally:
        db.close()
    assert claim is not None
    final = sync_engine.execute_job(
        factory, job_id, "worker-cancel", claim["lease_token"], sleep_fn=lambda _s: None
    )
    assert final == "CANCELLED"
    assert state["iterations"] == 3
    detail = client.get(f"/api/admin/data-sync/jobs/{job_id}", headers=headers).json()
    assert detail["status"] == "CANCELLED"


def test_dataset_timeout_effective_for_long_task(api_client):
    """Timeout có hiệu lực ngay giữa dataset (qua checkpoint), không chờ hết vòng."""
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory)
    register_provider(FakeProvider("cafef", ("news",)))

    created = _create_job(
        client,
        headers,
        {
            "job_type": "news",
            "scope": {"type": "all"},
            "confirm_all": True,
            "options": {"timeout_seconds": 30},
        },
    )
    assert created.status_code == 200, created.text
    job_id = int(created.json()["id"])
    db = factory()
    try:
        claim = sync_jobs.claim_job(db, worker_id="worker-timeout", lease_seconds=60)
    finally:
        db.close()
    assert claim is not None and claim["job_id"] == job_id

    ticks = {"value": 0.0}

    def fake_clock() -> float:
        ticks["value"] += 100.0
        return ticks["value"]

    final = sync_engine.execute_job(
        factory,
        job_id,
        "worker-timeout",
        claim["lease_token"],
        sleep_fn=lambda _s: None,
        clock=fake_clock,
    )
    assert final == "FAILED"
    detail = client.get(f"/api/admin/data-sync/jobs/{job_id}", headers=headers).json()
    assert detail["status"] == "FAILED"
    assert "thời gian" in (detail["error_message"] or "").lower()
    db = factory()
    try:
        items = sync_jobs.list_job_items(db, job_id)["items"]
        assert all(item["status"] == "CANCELLED" for item in items)
    finally:
        db.close()


def test_checkpoint_renews_lease_during_long_job(api_client):
    """Lease được gia hạn ngay trong lúc chạy đơn vị dài ⇒ không hết hạn giữa chừng."""
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory)
    observed: dict[str, object] = {}

    def handler(job_type, key, should_cancel):
        db = factory()
        try:
            before = db.execute(
                text("SELECT lease_expires_at FROM sync_jobs ORDER BY id DESC LIMIT 1")
            ).scalar()
            observed["before"] = before
        finally:
            db.close()
        if should_cancel is not None:
            should_cancel()  # tick ⇒ heartbeat gia hạn lease
        db = factory()
        try:
            after = db.execute(
                text("SELECT lease_expires_at FROM sync_jobs ORDER BY id DESC LIMIT 1")
            ).scalar()
            observed["after"] = after
        finally:
            db.close()
        return ItemOutcome(status="success", records_updated=1, source_code="cafef")

    register_provider(FakeProvider("cafef", ("news",), handler=handler))
    created = _create_job(
        client,
        headers,
        {"job_type": "news", "scope": {"type": "all"}, "confirm_all": True},
    )
    assert created.status_code == 200, created.text
    job_id = int(created.json()["id"])
    db = factory()
    try:
        claim = sync_jobs.claim_job(db, worker_id="worker-lease", lease_seconds=60)
    finally:
        db.close()
    assert claim is not None

    base = datetime.utcnow()
    result = sync_engine.execute_job(
        factory,
        job_id,
        "worker-lease",
        claim["lease_token"],
        sleep_fn=lambda _s: None,
        now_fn=lambda: base,
    )
    assert result == "SUCCESS"
    assert observed["before"] is not None and observed["after"] is not None
    # Giá trị lease sau tick phải >= trước tick (được gia hạn thêm 60s).
    assert str(observed["after"]) >= str(observed["before"])


def test_retry_only_creates_failed_symbols(api_client):
    """Retry toàn bộ không chạy lại mã đã SUCCESS ⇒ không ghi dữ liệu trùng."""
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory)

    def handler(job_type, symbol):
        if symbol == "VNM":
            return ItemOutcome(status="failed", message="Nguồn lỗi thử", source_code="cafef")
        return ItemOutcome(status="success", records_updated=1, source_code="cafef")

    register_provider(FakeProvider("cafef", ("prices",), handler=handler))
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
    job_id = int(created.json()["id"])
    db = factory()
    try:
        claim = sync_jobs.claim_job(db, worker_id="worker-retry", lease_seconds=120)
    finally:
        db.close()
    assert sync_engine.execute_job(
        factory, job_id, "worker-retry", claim["lease_token"], sleep_fn=lambda _s: None
    ) == "PARTIAL_SUCCESS"

    retried = client.post(f"/api/admin/data-sync/jobs/{job_id}/retry", headers=headers)
    assert retried.status_code == 200, retried.text
    new_job = retried.json()["job"]
    assert new_job["total_items"] == 1
    items = client.get(f"/api/admin/data-sync/jobs/{new_job['id']}/items", headers=headers).json()
    assert [item["symbol"] for item in items["items"]] == ["VNM"]


def test_force_resync_only_supported_for_symbol_jobs(api_client):
    """force_resync bị từ chối 422 với dataset (không âm thầm bỏ qua tùy chọn)."""
    client, factory = api_client
    headers = _headers_for(factory)
    rejected = _create_job(
        client,
        headers,
        {
            "job_type": "news",
            "scope": {"type": "all"},
            "confirm_all": True,
            "options": {"only_new": False, "force_resync": True},
        },
    )
    assert rejected.status_code == 422, rejected.text
    assert "force_resync" in rejected.json()["detail"]
    assert catalog.supports_force_resync("prices") is True
    assert catalog.supports_force_resync("news") is False


def test_data_quality_check_runs_as_background_job(api_client):
    """Data Quality Check chạy nền qua job engine (không giữ request Admin)."""
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory)

    created = client.post("/api/admin/data-quality/check-jobs", headers=headers)
    assert created.status_code == 200, created.text
    job = created.json()
    assert job["job_type"] == "data_quality_check" and job["status"] == "PENDING"
    assert job["source_code"] == "internal"

    db = factory()
    try:
        claim = sync_jobs.claim_job(db, worker_id="worker-dq", lease_seconds=120)
    finally:
        db.close()
    assert claim is not None and claim["job_id"] == int(job["id"])
    final = sync_engine.execute_job(
        factory, int(job["id"]), "worker-dq", claim["lease_token"], sleep_fn=lambda _s: None
    )
    assert final == "SUCCESS"
    detail = client.get(f"/api/admin/data-sync/jobs/{job['id']}", headers=headers).json()
    assert detail["status"] == "SUCCESS"
    issues = client.get("/api/admin/data-quality", headers=headers)
    assert issues.status_code == 200


# --------------------------------------------------- TASK 03/04 — Remote Worker
RESOURCES_PAYLOAD = {
    "cpu_percent": 12.5,
    "memory_percent": 41.0,
    "mem_used_bytes": 210_000_000,
    "mem_total_bytes": 512_000_000,
    "disk_percent": 33.0,
    "disk_free_bytes": 6_000_000_000,
    "disk_total_bytes": 20_000_000_000,
    "load_avg_1m": 0.2,
}
OUTBOX_PAYLOAD = {"pending": 3, "bytes": 1024, "dead": 0}


def test_remote_worker_full_flow_idempotent_and_resources(api_client, settings_env):
    """VPS Collector: register → heartbeat → claim → lease → progress → result."""
    client, factory = api_client
    _enable_collector(settings_env)
    _seed_credential(factory)
    _seed_stocks(factory)
    headers = _headers_for(factory)

    created = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbols", "symbols": ["FPT", "VNM"]}},
    )
    assert created.status_code == 200, created.text
    job_id = int(created.json()["id"])

    registered = _signed_request(
        client,
        "POST",
        "/api/collector/sync/register",
        {
            "name": "VPS Collector 512MB",
            "version": "1.0.0",
            "platform": "linux-x86_64",
            "capabilities": [
                "prices",
                "company_profile",
                "events",
                "news",
                "financial_indicators",
            ],
            "max_concurrent": 1,
            "resources": RESOURCES_PAYLOAD,
            "outbox": OUTBOX_PAYLOAD,
        },
    )
    assert registered.status_code == 200, registered.text
    assert registered.json()["worker"]["transport"] == "api"

    heartbeat = _signed_request(
        client,
        "POST",
        "/api/collector/sync/heartbeat",
        {"status": "IDLE", "resources": RESOURCES_PAYLOAD, "outbox": OUTBOX_PAYLOAD},
    )
    assert heartbeat.status_code == 200, heartbeat.text
    assert heartbeat.json()["enabled"] is True

    claim = _signed_request(
        client,
        "POST",
        "/api/collector/sync/jobs/claim",
        {"capabilities": ["prices"], "lease_seconds": 90, "max_concurrent": 1},
    )
    assert claim.status_code == 200, claim.text
    job = claim.json()["job"]
    assert job is not None and job["job_id"] == job_id and job["job_type"] == "prices"
    assert [item["symbol"] for item in job["items"]] == ["FPT", "VNM"]
    token = job["lease_token"]

    renew = _signed_request(
        client,
        "POST",
        f"/api/collector/sync/jobs/{job_id}/lease",
        {"lease_token": token},
    )
    assert renew.status_code == 200 and renew.json()["active"] is True

    progress = _signed_request(
        client,
        "POST",
        f"/api/collector/sync/jobs/{job_id}/progress",
        {
            "lease_token": token,
            "stage": "prices",
            "current": 1,
            "total": 2,
            "message": "Đang xử lý FPT",
            "checkpoint": {"done": 1},
        },
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["cancel_requested"] is False

    result_payload = {
        "lease_token": token,
        "status": "success",
        "items": [
            {
                "item_key": "FPT",
                "status": "SUCCESS",
                "records_updated": 1,
                "source_code": "cafef",
            },
            {
                "item_key": "VNM",
                "status": "SUCCESS",
                "records_updated": 1,
                "source_code": "cafef",
            },
        ],
    }
    result = _signed_request(
        client, "POST", f"/api/collector/sync/jobs/{job_id}/result", result_payload
    )
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["status"] == "SUCCESS" and body["applied_items"] == 2

    # Gửi lặp (retry mạng) ⇒ idempotent, không ghi lại.
    again = _signed_request(
        client, "POST", f"/api/collector/sync/jobs/{job_id}/result", result_payload
    )
    assert again.status_code == 200, again.text
    assert again.json()["already_reported"] is True
    assert again.json()["status"] == "SUCCESS"

    detail = client.get(f"/api/admin/data-sync/jobs/{job_id}", headers=headers).json()
    assert detail["status"] == "SUCCESS" and detail["worker_id"] == COLLECTOR_ID
    assert detail["success_items"] == 2

    workers = client.get("/api/admin/data-sync/workers", headers=headers).json()
    worker = next(w for w in workers["workers"] if w["worker_id"] == COLLECTOR_ID)
    assert worker["transport"] == "api" and worker["platform"] == "linux-x86_64"
    assert worker["resources"]["memory_percent"] == 41.0
    assert worker["outbox"]["pending"] == 3 and worker["outbox"]["dead"] == 0


def test_remote_worker_capability_routing(api_client, settings_env):
    """Worker chỉ nhận job thuộc capability được hỗ trợ (VPS Collector 512MB)."""
    client, factory = api_client
    _enable_collector(settings_env)
    _seed_credential(factory)
    _seed_stocks(factory)
    headers = _headers_for(factory)

    _signed_request(
        client,
        "POST",
        "/api/collector/sync/register",
        {
            "name": "VPS Collector nhẹ",
            "version": "1.0.0",
            "capabilities": ["company_profile"],
            "max_concurrent": 1,
        },
    )
    prices_job = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    assert prices_job.status_code == 200, prices_job.text

    claim = _signed_request(
        client,
        "POST",
        "/api/collector/sync/jobs/claim",
        {"capabilities": ["company_profile"], "lease_seconds": 60, "max_concurrent": 1},
    )
    assert claim.status_code == 200, claim.text
    assert claim.json()["job"] is None

    profile_job = _create_job(
        client,
        headers,
        {"job_type": "company_profile", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    assert profile_job.status_code == 200, profile_job.text
    claim_profile = _signed_request(
        client,
        "POST",
        "/api/collector/sync/jobs/claim",
        {"capabilities": ["company_profile"], "lease_seconds": 60, "max_concurrent": 1},
    )
    assert claim_profile.status_code == 200
    job = claim_profile.json()["job"]
    assert job is not None and job["job_id"] == int(profile_job.json()["id"])


def test_remote_worker_stale_lease_rejected(api_client, settings_env):
    """Worker cũ gửi kết quả muộn sau khi worker mới nhận job ⇒ 409 stale_lease."""
    client, factory = api_client
    _enable_collector(settings_env)
    _seed_credential(factory, COLLECTOR_ID)
    _seed_credential(factory, OTHER_COLLECTOR)
    _seed_stocks(factory)
    headers = _headers_for(factory)

    created = _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbols", "symbols": ["FPT", "VNM"]}},
    )
    job_id = int(created.json()["id"])

    for collector_id in (COLLECTOR_ID, OTHER_COLLECTOR):
        _signed_request(
            client,
            "POST",
            "/api/collector/sync/register",
            {"name": collector_id, "capabilities": ["prices"], "max_concurrent": 1},
            collector_id=collector_id,
        )

    claim_old = _signed_request(
        client,
        "POST",
        "/api/collector/sync/jobs/claim",
        {"capabilities": ["prices"], "lease_seconds": 60, "max_concurrent": 1},
        collector_id=COLLECTOR_ID,
    )
    old_token = claim_old.json()["job"]["lease_token"]

    # Lease hết hạn ⇒ phục hồi & worker mới nhận job.
    db = factory()
    try:
        future = datetime.utcnow() + timedelta(minutes=10)
        assert sync_jobs.recover_stale_jobs(db, now=future)
        claimed_new = sync_jobs.claim_job(
            db, worker_id=OTHER_COLLECTOR, lease_seconds=60, now=future
        )
        assert claimed_new is not None and claimed_new["job_id"] == job_id
    finally:
        db.close()

    stale = _signed_request(
        client,
        "POST",
        f"/api/collector/sync/jobs/{job_id}/result",
        {
            "lease_token": old_token,
            "status": "success",
            "items": [{"item_key": "FPT", "status": "SUCCESS", "records_updated": 1}],
        },
        collector_id=COLLECTOR_ID,
    )
    assert stale.status_code == 409, stale.text
    detail = client.get(f"/api/admin/data-sync/jobs/{job_id}", headers=headers).json()
    assert detail["status"] == "RUNNING" and detail["worker_id"] == OTHER_COLLECTOR
    assert detail["success_items"] == 0


def test_unified_scheduler_lock_and_legacy_bridge(api_client, settings_env):
    """Một scheduler duy nhất: khóa DB chặn 2 tiến trình; cầu nối lịch Collector cũ."""
    client, factory = api_client
    settings_env(SYNC_LEGACY_COLLECTOR_SCHEDULER_ENABLED="false")
    headers = _headers_for(factory)
    _seed_stocks(factory)

    db = factory()
    try:
        # Legacy scheduler tự tắt ⇒ Collector cũ không tự tạo job theo lịch.
        assert collector_service.ensure_due_jobs(db) == 0
        created = sync_hub.run_unified_scheduler(db, owner="worker-main")
        assert created["acquired"] is True
        assert created["created_jobs"] >= 1
        from_legacy = [item for item in created["legacy_tasks"] if item["status"] == "CREATED"]
        assert from_legacy, created
    finally:
        db.close()

    # Tiến trình khác đang giữ khóa ⇒ scheduler thứ hai không chạy.
    db = factory()
    try:
        assert sync_control.acquire_lock(
            db, sync_hub.SCHEDULER_LOCK, "other-scheduler", ttl_seconds=60
        )
        blocked = sync_hub.run_unified_scheduler(db, owner="worker-second")
        assert blocked["acquired"] is False and blocked["skipped"] == "lock_held"
        sync_control.release_lock(db, sync_hub.SCHEDULER_LOCK, "other-scheduler")
    finally:
        db.close()


def test_unified_overview_endpoint_merges_both_systems(api_client):
    """Trung tâm đồng bộ trên Admin: 1 endpoint gộp job engine + Collector cũ."""
    client, factory = api_client
    _seed_stocks(factory)
    headers = _headers_for(factory)
    _create_job(
        client,
        headers,
        {"job_type": "prices", "scope": {"type": "symbol", "symbols": ["FPT"]}},
    )
    response = client.get("/api/admin/data-sync/overview", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["engine"]["counts"]["pending"] >= 1
    assert body["legacy_collector_queue"]["available"] is True
    assert body["scheduler"]["unified_enabled"] is True
    assert "collectors" in body and "schedules" in body


def test_cafef_provider_price_source_timestamp_guard(api_client, monkeypatch):
    """Kiểm tra timestamp nguồn trước khi cập nhật giá — không ghi đè giá mới hơn."""
    client, factory = api_client
    _seed_stocks(factory)
    from app.scripts import sync_prices_stocks
    from app.services.data_providers import get_provider

    now_ms = int(time.time() * 1000)
    older_ms = now_ms - 3_600_000
    newer_payload = {"Gia": 25.0, "GiaThamChieu": 24.5, "ThoiGian": f"/Date({now_ms})/"}
    older_payload = {"Gia": 21.0, "GiaThamChieu": 24.5, "ThoiGian": f"/Date({older_ms})/"}
    monkeypatch.setattr(
        sync_prices_stocks, "get_Company_Realtime_Price", lambda symbol: newer_payload
    )
    provider = get_provider("cafef")
    assert provider is not None

    db = factory()
    try:
        first = provider.sync_symbol(
            db, job_type="prices", symbol="FPT", options={"only_new": False}
        )
        assert first.status == "success" and first.records_updated == 1
        row = db.execute(
            text("SELECT current_price, price_source_at, price_fetched_at FROM stocks WHERE symbol = 'FPT'")
        ).mappings().first()
        assert float(row["current_price"]) == 25000.0
        assert row["price_source_at"] is not None and row["price_fetched_at"] is not None

        # Nguồn trả dữ liệu cũ hơn ⇒ không được ghi đè.
        monkeypatch.setattr(
            sync_prices_stocks, "get_Company_Realtime_Price", lambda symbol: older_payload
        )
        second = provider.sync_symbol(
            db, job_type="prices", symbol="FPT", options={"only_new": False}
        )
        assert second.status == "skipped"
        assert "cũ hơn" in (second.message or "")
        after = db.execute(
            text("SELECT current_price FROM stocks WHERE symbol = 'FPT'")
        ).mappings().first()
        assert float(after["current_price"]) == 25000.0

        # only_new: giá mới nhưng không đổi & vừa cập nhật ⇒ bỏ qua.
        monkeypatch.setattr(
            sync_prices_stocks, "get_Company_Realtime_Price", lambda symbol: newer_payload
        )
        third = provider.sync_symbol(
            db, job_type="prices", symbol="FPT", options={"only_new": True, "force_resync": False}
        )
        assert third.status == "skipped"
    finally:
        db.close()







