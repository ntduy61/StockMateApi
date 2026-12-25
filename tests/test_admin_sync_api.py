"""Kiểm thử API quản trị Trung tâm đồng bộ (ADMIN05B / TASK 03).

- Mọi endpoint require_admin (anonymous 401, user 403).
- Thao tác thay đổi ghi audit (sync.run, sync.schedule.update, sync.job.cancel,
  sync.job.retry); không trả credential/secret/lease_token.
- Tổng quan/collectors/tasks/jobs/outbox/notify/errors phản ánh dữ liệu thật.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from app.core.security import create_access_token, password_hash
from app.models.models import User
from app.schemas.collector import JobResultRequest
from app.services import collector_service as service
from app.services.session_service import create_session

PWD = "UserSecret123!"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _headers_for(factory, username: str, *, role: str = "admin") -> dict[str, str]:
    db = factory()
    try:
        row = (
            db.execute(
                text("SELECT id FROM users WHERE username = :u"), {"u": username}
            ).first()
        )
        if row is None:
            db.execute(
                text(
                    "INSERT INTO users (username, email, password_hash, full_name, "
                    "role, is_active) VALUES (:u, :e, :p, :u, :r, 1)"
                ),
                {
                    "u": username,
                    "e": f"{username}@example.com",
                    "p": password_hash.hash(PWD),
                    "r": role,
                },
            )
            db.commit()
            row = (
                db.execute(
                    text("SELECT id FROM users WHERE username = :u"), {"u": username}
                ).first()
            )
        user = db.get(User, int(row[0]))
        session, _raw = create_session(
            db, user, device_name="Test", user_agent="pytest", ip_address="127.0.0.1"
        )
        token = create_access_token(user, session_id=int(session.id))
        return {"Authorization": f"Bearer {token}"}
    finally:
        db.close()


def _seed_stocks(factory, symbols=("FPT", "VNM", "MWG")) -> None:
    db = factory()
    try:
        for symbol in symbols:
            db.execute(
                text(
                    "INSERT OR IGNORE INTO stocks (symbol, name, exchange) "
                    "VALUES (:s, :s, 'HOSE')"
                ),
                {"s": symbol},
            )
        db.commit()
    finally:
        db.close()


def test_admin_sync_endpoints_require_admin(api_client):
    client, factory = api_client
    for path in (
        "/api/admin/sync/overview",
        "/api/admin/sync/collectors",
        "/api/admin/sync/tasks",
        "/api/admin/sync/jobs",
        "/api/admin/sync/outbox",
        "/api/admin/sync/notify-queue",
        "/api/admin/sync/errors",
    ):
        assert client.get(path).status_code == 401, path
    user_headers = _headers_for(factory, "normal_sync_user", role="user")
    for path in (
        "/api/admin/sync/overview",
        "/api/admin/sync/jobs",
        "/api/admin/sync/tasks",
    ):
        assert client.get(path, headers=user_headers).status_code == 403, path
    admin_headers = _headers_for(factory, "adm_sync")
    overview = client.get("/api/admin/sync/overview", headers=admin_headers)
    assert overview.status_code == 200, overview.text
    raw = overview.text.lower()
    for forbidden in ("collector_secret", "master_key", "password", "lease_token"):
        assert forbidden not in raw, forbidden
    body = overview.json()
    assert "api_server" in body and "collectors" in body
    assert "jobs_summary" in body and "data_freshness" in body
    assert "notify_queue" in body and "outbox" in body


def test_collectors_online_status_and_heartbeat_series(api_client):
    client, factory = api_client
    admin_headers = _headers_for(factory, "adm_sync")
    now = _utcnow()
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO collector_credentials (collector_id, name, is_active) "
                "VALUES ('collector-1', 'VPS 1', 1)"
            )
        )
        db.execute(
            text(
                "INSERT INTO collector_heartbeats (collector_id, collected_at, "
                "queue_pending, queue_bytes, queue_dead, version, hostname, "
                "uptime_seconds, cpu_percent, memory_percent, mem_used_bytes, "
                "mem_total_bytes, disk_percent, load_avg_1m) VALUES "
                "('collector-1', :old, 4, 400, 1, '1.1.0', 'vps1', 100, 5.0, 30.0, "
                "150000000, 512000000, 40.0, 0.1), "
                "('collector-1', :new, 2, 200, 0, '1.1.0', 'vps1', 400, 42.5, 45.5, "
                "230000000, 512000000, 41.0, 0.8)"
            ),
            {"old": now - timedelta(minutes=10), "new": now - timedelta(seconds=5)},
        )
        db.commit()
    finally:
        db.close()
    collectors = client.get("/api/admin/sync/collectors", headers=admin_headers).json()
    item = collectors["collectors"][0]
    assert item["collector_id"] == "collector-1"
    assert item["online"] is True
    assert item["version"] == "1.1.0" and item["uptime_seconds"] == 400
    assert item["resources"]["cpu_percent"] == 42.5
    assert item["resources"]["memory_percent"] == 45.5
    assert item["queue"] == {"pending": 2, "bytes": 200, "dead": 0}
    assert "company_profile" in collectors["allowed_tasks"]
    assert "financial_indicators" in collectors["allowed_tasks"]

    series = client.get(
        "/api/admin/sync/collectors/collector-1/heartbeats?limit=10",
        headers=admin_headers,
    ).json()
    assert series["count"] == 2
    assert [point["cpu_percent"] for point in series["points"]] == [5.0, 42.5]

def test_trigger_sync_all_and_specific_symbols_with_audit(api_client):
    client, factory = api_client
    admin_headers = _headers_for(factory, "adm_sync")
    _seed_stocks(factory)
    all_run = client.post(
        "/api/admin/sync/run",
        headers=admin_headers,
        json={"job_type": "prices", "scope": "all"},
    )
    assert all_run.status_code == 200, all_run.text
    body = all_run.json()
    assert body["ok"] is True and body["jobs_created"] == 1
    assert body["symbols"] == 3 and body["priority"] == 10

    specific = client.post(
        "/api/admin/sync/run",
        headers=admin_headers,
        json={"job_type": "news", "scope": "symbols", "symbols": ["fpt", "VNM"]},
    )
    assert specific.status_code == 200, specific.text
    assert specific.json()["symbols"] == 2

    unknown = client.post(
        "/api/admin/sync/run",
        headers=admin_headers,
        json={"job_type": "prices", "scope": "symbols", "symbols": ["ZZZ"]},
    )
    assert unknown.status_code == 422

    bad_field = client.post(
        "/api/admin/sync/run",
        headers=admin_headers,
        json={"job_type": "prices", "scope": "all", "sql": "DROP TABLE stocks"},
    )
    assert bad_field.status_code == 422

    db = factory()
    try:
        jobs = db.execute(
            text("SELECT job_type, priority, payload FROM collector_jobs ORDER BY id")
        ).mappings().all()
        audits = db.execute(
            text(
                "SELECT action, target_username FROM admin_audit_logs "
                "WHERE action = 'sync.run' ORDER BY id"
            )
        ).mappings().all()
    finally:
        db.close()
    assert len(jobs) == 2
    assert jobs[0]["job_type"] == "prices" and int(jobs[0]["priority"]) == 10
    assert "FPT" in jobs[1]["payload"]
    assert len(audits) == 2
    assert audits[0]["target_username"] == "sync:prices"


def test_schedule_update_validation_and_audit(api_client):
    client, factory = api_client
    admin_headers = _headers_for(factory, "adm_sync")
    tasks = client.get("/api/admin/sync/tasks", headers=admin_headers).json()
    names = {task["task_name"] for task in tasks["tasks"]}
    assert {
        "prices",
        "news",
        "company_profile",
        "events",
        "financial_indicators",
    } <= names
    assert any(
        item["task_name"] == "price_history" for item in tasks["unsupported_tasks"]
    )

    updated = client.patch(
        "/api/admin/sync/tasks/prices/schedule",
        headers=admin_headers,
        json={
            "enabled": True,
            "interval_minutes": 10,
            "priority": 5,
            "window_start": "09:00",
            "window_end": "11:30",
            "business_days_only": True,
            "symbol_limit": 80,
        },
    )
    assert updated.status_code == 200, updated.text
    task = updated.json()["task"]
    assert task["interval_minutes"] == 10 and task["priority"] == 5
    assert task["window_start"] == "09:00" and task["business_days_only"] is True

    assert (
        client.patch(
            "/api/admin/sync/tasks/unknown/schedule",
            headers=admin_headers,
            json={"enabled": False},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            "/api/admin/sync/tasks/prices/schedule",
            headers=admin_headers,
            json={"window_start": "9am", "window_end": "11:30"},
        ).status_code
        == 422
    )
    cleared = client.patch(
        "/api/admin/sync/tasks/prices/schedule",
        headers=admin_headers,
        json={"window_start": None, "window_end": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert (
        client.patch(
            "/api/admin/sync/tasks/prices/schedule",
            headers=admin_headers,
            json={"window_start": "09:00"},
        ).status_code
        == 422
    )
    # Khôi phục khung giờ để các kiểm tra bên dưới ổn định.
    restored = client.patch(
        "/api/admin/sync/tasks/prices/schedule",
        headers=admin_headers,
        json={"window_start": "09:00", "window_end": "11:30"},
    )
    assert restored.status_code == 200, restored.text
    assert (
        client.patch(
            "/api/admin/sync/tasks/prices/schedule",
            headers=admin_headers,
            json={"enabled": True, "interval_minutes": 0},
        ).status_code
        == 422
    )
    db = factory()
    try:
        row = (
            db.execute(
                text(
                    "SELECT enabled, interval_minutes, priority, window_start, "
                    "window_end, business_days_only, symbol_limit, updated_by "
                    "FROM collector_task_schedules WHERE task_name = 'prices'"
                )
            )
            .mappings()
            .first()
        )
        audits = db.execute(
            text(
                "SELECT COUNT(*) FROM admin_audit_logs "
                "WHERE action = 'sync.schedule.update'"
            )
        ).scalar()
    finally:
        db.close()
    assert row["enabled"] == 1 and int(row["interval_minutes"]) == 10
    assert int(row["priority"]) == 5 and row["window_start"] == "09:00"
    assert int(row["business_days_only"]) == 1 and int(row["symbol_limit"]) == 80
    assert row["updated_by"] == "adm_sync"
    # 3 cập nhật hợp lệ (ban đầu + xoá khung giờ + khôi phục); request lỗi không audit.
    assert int(audits) == 3


def test_jobs_list_detail_cancel_and_retry(api_client):
    client, factory = api_client
    admin_headers = _headers_for(factory, "adm_sync")
    _seed_stocks(factory)
    created = client.post(
        "/api/admin/sync/run",
        headers=admin_headers,
        json={"job_type": "prices", "scope": "all"},
    ).json()
    job_id = created["job_ids"][0]

    listing = client.get("/api/admin/sync/jobs", headers=admin_headers)
    assert listing.status_code == 200
    assert "lease_token" not in listing.text.lower()
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["status"] == "queued"

    detail = client.get(f"/api/admin/sync/jobs/{job_id}", headers=admin_headers).json()
    assert detail["id"] == job_id and detail["job_type"] == "prices"
    assert detail["payload"]["symbols_total"] == 3
    assert "lease_token" not in str(detail).lower()
    assert (
        client.get("/api/admin/sync/jobs/99999", headers=admin_headers).status_code
        == 404
    )

    cancelled = client.post(
        f"/api/admin/sync/jobs/{job_id}/cancel", headers=admin_headers
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    again = client.post(f"/api/admin/sync/jobs/{job_id}/cancel", headers=admin_headers)
    assert again.status_code == 409

    retried = client.post(f"/api/admin/sync/jobs/{job_id}/retry", headers=admin_headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "queued"

    db = factory()
    try:
        db.execute(
            text(
                "UPDATE collector_jobs SET status = 'failed', attempts = 3, "
                "finished_at = :now WHERE id = :id"
            ),
            {"now": _utcnow(), "id": job_id},
        )
        db.commit()
    finally:
        db.close()
    retry_failed = client.post(
        f"/api/admin/sync/jobs/{job_id}/retry", headers=admin_headers
    )
    assert retry_failed.status_code == 200, retry_failed.text
    assert retry_failed.json()["status"] == "queued"

    db = factory()
    try:
        claimed = service.claim_job(
            db, "collector-y", ["prices"], now=_utcnow(), auto_create=False
        )
        assert claimed is not None and claimed["job_id"] == job_id
    finally:
        db.close()
    leased_cancel = client.post(
        f"/api/admin/sync/jobs/{job_id}/cancel", headers=admin_headers
    )
    assert leased_cancel.status_code == 200
    assert leased_cancel.json()["status"] == "leased"
    assert leased_cancel.json()["cancel_requested"] is True

    db = factory()
    try:
        actions = {
            row[0]
            for row in db.execute(
                text("SELECT action FROM admin_audit_logs WHERE action LIKE 'sync.%'")
            ).all()
        }
    finally:
        db.close()
    assert "sync.job.cancel" in actions
    assert "sync.job.retry" in actions


def test_overview_outbox_notify_and_errors_from_real_data(api_client):
    client, factory = api_client
    admin_headers = _headers_for(factory, "adm_sync")
    _seed_stocks(factory)
    now = _utcnow()
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO collector_credentials (collector_id, name, is_active) "
                "VALUES ('collector-2', 'VPS 2', 1)"
            )
        )
        db.execute(
            text(
                "INSERT INTO collector_heartbeats (collector_id, collected_at, "
                "queue_pending, queue_bytes, queue_dead, last_error, version, "
                "hostname, uptime_seconds) VALUES ('collector-2', :now, 2, 500, "
                "1, 'mất kết nối tạm thời', '1.1.0', 'vps2', 50)"
            ),
            {"now": now - timedelta(seconds=5)},
        )
        db.execute(
            text(
                "INSERT INTO news_notify_queue (news_id, status, attempts, "
                "last_error, created_at) VALUES (101, 'pending', 1, NULL, :now), "
                "(102, 'failed', 5, 'push lỗi', :now)"
            ),
            {"now": now},
        )
        db.execute(
            text(
                "INSERT INTO collector_sync_results (job_id, collector_id, "
                "job_type, status, records_affected, failed, message, created_at) "
                "VALUES (1, 'collector-2', 'news', 'failed', 2, 1, 'lỗi nguồn', :now)"
            ),
            {"now": now},
        )
        db.execute(
            text(
                "INSERT INTO sync_logs (task_name, symbol, started_at, finished_at, "
                "status, records_affected, error_message) VALUES "
                "('collector_news', 'FPT', :now, :now, 'partial', 2, '1 item lỗi')"
            ),
            {"now": now},
        )
        db.commit()
    finally:
        db.close()

    overview = client.get("/api/admin/sync/overview", headers=admin_headers).json()
    assert overview["collectors"][0]["online"] is True
    assert overview["outbox"]["total_pending"] == 2
    assert overview["outbox"]["total_dead"] == 1
    assert overview["outbox"]["total_bytes"] == 500
    assert overview["notify_queue"]["stats"]["pending"] == 1
    assert overview["notify_queue"]["stats"]["failed"] == 1
    assert overview["recent_errors"]
    freshness = overview["data_freshness"]
    assert freshness["market_status"] in {
        "market_open",
        "outside_session",
        "market_closed",
    }
    assert freshness["market_status_label"]
    assert "latest_price_update" in freshness and "issues" in freshness

    outbox = client.get("/api/admin/sync/outbox", headers=admin_headers).json()
    assert outbox["total_pending"] == 2
    queue = client.get(
        "/api/admin/sync/notify-queue?limit=10", headers=admin_headers
    ).json()
    assert queue["stats"]["total"] == 2
    assert len(queue["recent"]) == 2
    errors = client.get("/api/admin/sync/errors?limit=10", headers=admin_headers).json()
    sources = {item["source"] for item in errors["items"]}
    assert {"collector_result", "sync_log", "heartbeat"} <= sources

