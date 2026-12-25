"""Regression test ADMIN05B (TASK 01–02) cho Collector API.

Kiểm tra các lỗi ADMIN05A đã phát hiện:
- Giá dùng timestamp nguồn (ThoiGian) tách khỏi fetched_at, chống ghi đè giá cũ,
  kiểm tra đơn vị VNĐ + độ chính xác, an toàn khi gửi đồng thời/đến muộn.
- Báo cáo kết quả hỗ trợ partial / pending_delivery / cancelled; records_affected
  là số API xác nhận.
- Lease token + hạn lease + phục hồi job bị gián đoạn + tiến độ/hủy.
- Nguồn mới (hồ sơ doanh nghiệp, sự kiện, chỉ số tài chính) idempotent + cô lập.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.schemas.collector import JobProgressRequest, JobResultRequest
from app.services import collector_service as service
from test_collector_api import (  # noqa: F401
    COLLECTOR_ID,
    OTHER_COLLECTOR,
    _enable,
    _request,
    _seed_credential,
    _seed_stocks,
)


def _dt_text(value) -> str:
    return str(value or "").replace("T", " ")[:19]


def _stock_price_row(factory, symbol: str):
    db = factory()
    try:
        return (
            db.execute(
                text(
                    "SELECT current_price, reference_price, change_percent, "
                    "price_source_at, price_fetched_at, price_updated_at "
                    "FROM stocks WHERE symbol = :symbol"
                ),
                {"symbol": symbol},
            )
            .mappings()
            .first()
        )
    finally:
        db.close()


def test_price_ingest_uses_source_time_and_blocks_stale_overwrite(
    api_client, settings_env
):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    _seed_stocks(factory)

    first = _request(
        client,
        "POST",
        "/api/collector/prices",
        {
            "batch_id": "batch-price-src1",
            "prices": [
                {
                    "symbol": "FPT",
                    "reference_price": 47500,
                    "current_price": 47050,
                    "change_percent": -1.05,
                    "source_time": "2026-12-19T03:00:00",
                    "fetched_at": "2026-12-19T03:00:05",
                }
            ],
        },
    )
    assert first.status_code == 200, first.text
    assert first.json()["updated"] == 1
    row = _stock_price_row(factory, "FPT")
    assert float(row["current_price"]) == 47050
    assert _dt_text(row["price_source_at"]) == "2026-12-19 03:00:00"
    assert _dt_text(row["price_fetched_at"]) == "2026-12-19 03:00:05"
    assert row["price_updated_at"] is not None

    # Giá cũ hơn (đến muộn) KHÔNG được ghi đè giá mới hơn.
    stale = _request(
        client,
        "POST",
        "/api/collector/prices",
        {
            "batch_id": "batch-price-old1",
            "prices": [
                {
                    "symbol": "FPT",
                    "reference_price": 47500,
                    "current_price": 46000,
                    "source_time": "2026-12-19T02:00:00",
                    "fetched_at": "2026-12-19T03:10:00",
                }
            ],
        },
    )
    assert stale.status_code == 200
    stale_body = stale.json()
    assert stale_body["updated"] == 0 and stale_body["stale_skipped"] == 1
    assert stale_body["skipped"] == 1
    row = _stock_price_row(factory, "FPT")
    assert float(row["current_price"]) == 47050
    assert _dt_text(row["price_source_at"]) == "2026-12-19 03:00:00"

    newer = _request(
        client,
        "POST",
        "/api/collector/prices",
        {
            "batch_id": "batch-price-new1",
            "prices": [
                {
                    "symbol": "FPT",
                    "reference_price": 47500,
                    "current_price": 48000,
                    "source_time": "2026-12-19T04:00:00",
                    "fetched_at": "2026-12-19T04:00:02",
                }
            ],
        },
    )
    assert newer.json()["updated"] == 1
    row = _stock_price_row(factory, "FPT")
    assert float(row["current_price"]) == 48000
    assert _dt_text(row["price_source_at"]) == "2026-12-19 04:00:00"
    again = _request(
        client,
        "POST",
        "/api/collector/prices",
        {
            "batch_id": "batch-price-new2",
            "prices": [
                {
                    "symbol": "FPT",
                    "reference_price": 47500,
                    "current_price": 48000,
                    "source_time": "2026-12-19T04:00:00",
                    "fetched_at": "2026-12-19T04:00:30",
                }
            ],
        },
    )
    assert again.json()["updated"] == 1

def test_price_ingest_validates_units_range_ratio_and_precision(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    _seed_stocks(factory)

    def post(prices):
        return _request(
            client,
            "POST",
            "/api/collector/prices",
            {"batch_id": "batch-price-val1", "prices": prices},
        )

    unit = post([{"symbol": "FPT", "current_price": 47.05}]).json()
    assert unit["updated"] == 0 and unit["failed"] == 1
    assert unit["errors"][0]["error"].startswith("price_unit_suspected")

    too_big = post([{"symbol": "FPT", "current_price": 50_000_000}]).json()
    assert too_big["failed"] == 1
    assert too_big["errors"][0]["error"].startswith("price_out_of_range")

    ratio = post(
        [{"symbol": "FPT", "reference_price": 1000, "current_price": 50000}]
    ).json()
    assert ratio["failed"] == 1
    assert ratio["errors"][0]["error"] == "price_ratio_out_of_range"

    valid = post(
        [
            {
                "symbol": "FPT",
                "reference_price": 47750,
                "current_price": 47051.234,
                "change_percent": 5.0,
            }
        ]
    ).json()
    assert valid["updated"] == 1 and valid["failed"] == 0
    row = _stock_price_row(factory, "FPT")
    assert float(row["current_price"]) == 47051.23
    assert abs(float(row["change_percent"]) - (-1.4626)) < 0.01


def test_heartbeat_stores_real_resource_metrics(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    response = _request(
        client,
        "POST",
        "/api/collector/heartbeat",
        {
            "collector_version": "1.1.0",
            "hostname": "collector-vps",
            "uptime_seconds": 1234,
            "queue": {"pending": 1, "bytes": 10, "oldest_age_seconds": 2, "dead": 3},
            "resources": {
                "cpu_percent": 12.5,
                "memory_percent": 40.2,
                "mem_used_bytes": 210_000_000,
                "mem_total_bytes": 512_000_000,
                "disk_percent": 33.3,
                "disk_free_bytes": 7_000_000_000,
                "disk_total_bytes": 10_000_000_000,
                "load_avg_1m": 0.42,
            },
        },
    )
    assert response.status_code == 200, response.text
    db = factory()
    try:
        row = (
            db.execute(
                text(
                    "SELECT queue_dead, cpu_percent, memory_percent, mem_used_bytes, "
                    "mem_total_bytes, disk_percent, disk_free_bytes, "
                    "disk_total_bytes, load_avg_1m, version FROM collector_heartbeats"
                )
            )
            .mappings()
            .first()
        )
    finally:
        db.close()
    assert int(row["queue_dead"]) == 3
    assert float(row["cpu_percent"]) == 12.5
    assert float(row["memory_percent"]) == 40.2
    assert int(row["mem_used_bytes"]) == 210_000_000
    assert int(row["mem_total_bytes"]) == 512_000_000
    assert float(row["disk_percent"]) == 33.3
    assert float(row["load_avg_1m"]) == 0.42
    assert row["version"] == "1.1.0"


def test_lease_token_expiry_stale_and_interrupted_recovery(api_client, settings_env):
    _client, factory = api_client
    _enable(settings_env, COLLECTOR_JOB_MAX_ATTEMPTS=3)
    _seed_credential(factory, COLLECTOR_ID)
    _seed_credential(factory, OTHER_COLLECTOR)
    _seed_stocks(factory)
    t0 = datetime(2026, 12, 19, 3, 0, 0)
    db = factory()
    try:
        job = service.claim_job(db, COLLECTOR_ID, ["news"], now=t0)
        assert job is not None and job["lease_token"]
        with pytest.raises(service.CollectorServiceError) as stale:
            service.complete_job(
                db,
                COLLECTOR_ID,
                job["job_id"],
                JobResultRequest(status="success", lease_token="sai-token"),
                now=t0,
            )
        assert stale.value.code == "stale_lease"

        with pytest.raises(service.CollectorServiceError) as missing:
            service.complete_job(
                db,
                COLLECTOR_ID,
                job["job_id"],
                JobResultRequest(status="success"),
                now=t0,
            )
        assert missing.value.code == "lease_token_required"

        with pytest.raises(service.CollectorServiceError) as expired:
            service.complete_job(
                db,
                COLLECTOR_ID,
                job["job_id"],
                JobResultRequest(status="success", lease_token=job["lease_token"]),
                now=t0 + timedelta(seconds=1000),
            )
        assert expired.value.code == "lease_expired"

        with pytest.raises(service.CollectorServiceError) as progress_bad:
            service.update_job_progress(
                db,
                COLLECTOR_ID,
                job["job_id"],
                JobProgressRequest(lease_token="sai", current=1, total=2),
                now=t0,
            )
        assert progress_bad.value.status_code == 409

        progress = service.update_job_progress(
            db,
            COLLECTOR_ID,
            job["job_id"],
            JobProgressRequest(
                lease_token=job["lease_token"],
                stage="news_list",
                current=1,
                total=2,
                message="FPT",
            ),
            now=t0,
        )
        assert progress["cancel_requested"] is False
        row = (
            db.execute(
                text(
                    "SELECT progress_current, progress_total, progress_message "
                    "FROM collector_jobs WHERE id = :id"
                ),
                {"id": job["job_id"]},
            )
            .mappings()
            .first()
        )
        assert int(row["progress_current"]) == 1 and int(row["progress_total"]) == 2
        assert row["progress_message"] == "FPT"

        recovered = service.recover_interrupted_jobs(
            db, now=t0 + timedelta(seconds=1000)
        )
        assert recovered["requeued"] >= 1
        row = (
            db.execute(
                text(
                    "SELECT status, lease_token, collector_id FROM collector_jobs "
                    "WHERE id = :id"
                ),
                {"id": job["job_id"]},
            )
            .mappings()
            .first()
        )
        assert row["status"] == "queued"
        assert row["lease_token"] is None and row["collector_id"] is None

        reclaimed = service.claim_job(
            db,
            OTHER_COLLECTOR,
            ["news"],
            now=t0 + timedelta(seconds=1001),
            auto_create=False,
        )
        assert reclaimed["job_id"] == job["job_id"]
        assert reclaimed["attempts"] == 2
        assert reclaimed["lease_token"] != job["lease_token"]
        with pytest.raises(service.CollectorServiceError) as old_lease:
            service.complete_job(
                db,
                OTHER_COLLECTOR,
                job["job_id"],
                JobResultRequest(status="success", lease_token=job["lease_token"]),
                now=t0 + timedelta(seconds=1002),
            )
        assert old_lease.value.code == "stale_lease"

        db.execute(
            text("UPDATE collector_jobs SET cancel_requested = 1 WHERE id = :id"),
            {"id": job["job_id"]},
        )
        db.commit()
        cancelled = service.complete_job(
            db,
            OTHER_COLLECTOR,
            job["job_id"],
            JobResultRequest(
                status="success",
                lease_token=reclaimed["lease_token"],
                records_affected=2,
            ),
            now=t0 + timedelta(seconds=1003),
        )
        assert cancelled["status"] == "cancelled"
    finally:
        db.close()


def test_job_report_partial_and_pending_delivery_statuses(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env, COLLECTOR_JOB_MAX_ATTEMPTS=3)
    _seed_credential(factory, COLLECTOR_ID)
    _seed_stocks(factory)

    claim = _request(
        client, "POST", "/api/collector/jobs/claim", {"job_types": ["news"]}
    )
    job = claim.json()["job"]
    assert job and job["lease_token"]
    report = _request(
        client,
        "POST",
        f"/api/collector/jobs/{job['job_id']}/result",
        {
            "status": "partial",
            "records_affected": 3,
            "failed": 1,
            "lease_token": job["lease_token"],
            "stats": {"confirmed": 3, "invalid_isolated": 1},
        },
    )
    assert report.status_code == 200, report.text
    assert report.json()["status"] == "partial"
    assert report.json()["will_retry"] is False

    claim2 = _request(
        client, "POST", "/api/collector/jobs/claim", {"job_types": ["prices"]}
    )
    job2 = claim2.json()["job"]
    report2 = _request(
        client,
        "POST",
        f"/api/collector/jobs/{job2['job_id']}/result",
        {
            "status": "pending_delivery",
            "records_affected": 0,
            "lease_token": job2["lease_token"],
            "stats": {"pending_items": 5},
        },
    )
    assert report2.status_code == 200, report2.text
    assert report2.json()["status"] == "pending_delivery"

    db = factory()
    try:
        statuses = {
            int(row["id"]): row["status"]
            for row in db.execute(
                text("SELECT id, status FROM collector_jobs")
            ).mappings().all()
        }
        assert statuses[int(job["job_id"])] == "partial"
        assert statuses[int(job2["job_id"])] == "pending_delivery"
        results = [
            row["status"]
            for row in db.execute(
                text("SELECT status FROM collector_sync_results ORDER BY id")
            ).mappings().all()
        ]
        assert results == ["partial", "pending_delivery"]
    finally:
        db.close()


def test_progress_endpoint_and_cancel_flag(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory, COLLECTOR_ID)
    _seed_stocks(factory)
    claim = _request(
        client, "POST", "/api/collector/jobs/claim", {"job_types": ["prices"]}
    )
    job = claim.json()["job"]
    bad = _request(
        client,
        "POST",
        f"/api/collector/jobs/{job['job_id']}/progress",
        {"lease_token": "sai", "stage": "prices", "current": 1, "total": 2},
    )
    assert bad.status_code == 409
    ok = _request(
        client,
        "POST",
        f"/api/collector/jobs/{job['job_id']}/progress",
        {
            "lease_token": job["lease_token"],
            "stage": "prices",
            "current": 1,
            "total": 2,
            "message": "FPT",
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["cancel_requested"] is False
    db = factory()
    try:
        db.execute(
            text("UPDATE collector_jobs SET cancel_requested = 1 WHERE id = :id"),
            {"id": job["job_id"]},
        )
        db.commit()
    finally:
        db.close()
    after = _request(
        client,
        "POST",
        f"/api/collector/jobs/{job['job_id']}/progress",
        {"lease_token": job["lease_token"], "stage": "prices", "current": 2, "total": 2},
    )
    assert after.status_code == 200 and after.json()["cancel_requested"] is True


def test_new_dataset_endpoints_ingest_idempotent_and_isolated(api_client, settings_env):
    client, factory = api_client
    _enable(settings_env)
    _seed_credential(factory)
    _seed_stocks(factory)

    profiles = _request(
        client,
        "POST",
        "/api/collector/company-profiles",
        {
            "batch_id": "batch-profile-01",
            "profiles": [
                {
                    "symbol": "FPT",
                    "website": "https://fpt.com.vn",
                    "description": "Tập đoàn FPT",
                    "logo_url": "https://cafefnew.mediacdn.vn/LOGO/FPT.jpg",
                },
                {"symbol": "ZZZ", "website": "https://zzz.vn"},
            ],
        },
    )
    assert profiles.status_code == 200, profiles.text
    assert profiles.json()["updated"] == 1 and profiles.json()["skipped"] == 1
    second_profile = _request(
        client,
        "POST",
        "/api/collector/company-profiles",
        {
            "batch_id": "batch-profile-02",
            "profiles": [{"symbol": "FPT", "website": "https://fpt.com.vn/new"}],
        },
    ).json()
    assert second_profile["updated"] == 1
    db = factory()
    try:
        stock = (
            db.execute(
                text(
                    "SELECT website, description, url_logo FROM stocks "
                    "WHERE symbol = 'FPT'"
                )
            )
            .mappings()
            .first()
        )
    finally:
        db.close()
    assert stock["website"] == "https://fpt.com.vn/new"
    assert stock["description"] == "Tập đoàn FPT"  # COALESCE không xoá dữ liệu cũ
    assert stock["url_logo"].endswith("FPT.jpg")

    events = _request(
        client,
        "POST",
        "/api/collector/events",
        {
            "batch_id": "batch-event-01",
            "events": [
                {
                    "symbol": "FPT",
                    "event_time": "2026-12-01T09:00:00",
                    "event_type": "1",
                    "contents": ["Cổ tức bằng Tiền, tỷ lệ 10%"],
                },
                {
                    "symbol": "ZZZ",
                    "event_time": "2026-12-01T09:00:00",
                    "event_type": "1",
                },
            ],
        },
    )
    assert events.status_code == 200, events.text
    assert events.json()["created"] == 1 and events.json()["skipped"] == 1
    resend_events = _request(
        client,
        "POST",
        "/api/collector/events",
        {
            "batch_id": "batch-event-02",
            "events": [
                {
                    "symbol": "FPT",
                    "event_time": "2026-12-01T09:00:00",
                    "event_type": "1",
                    "contents": ["Cổ tức bằng Tiền, tỷ lệ 10%"],
                }
            ],
        },
    ).json()
    assert resend_events["created"] == 0 and resend_events["updated"] == 1
    db = factory()
    try:
        event_count = db.execute(text("SELECT COUNT(*) FROM stock_events")).scalar()
        detail = db.execute(
            text("SELECT content FROM stock_event_details LIMIT 1")
        ).scalar()
    finally:
        db.close()
    assert int(event_count) == 1
    assert detail == "Cổ tức bằng Tiền, tỷ lệ 10%"

    financial = _request(
        client,
        "POST",
        "/api/collector/financial-indicators",
        {
            "batch_id": "batch-fin-01",
            "definitions": [{"code": "EPS", "name": "EPS", "metric_number": 1}],
            "items": [
                {
                    "symbol": "FPT",
                    "fiscal_year": 2025,
                    "fiscal_quarter": 0,
                    "metrics": {"EPS": 5.22, "ROE": 21.43},
                },
                {
                    "symbol": "ZZZ",
                    "fiscal_year": 2025,
                    "fiscal_quarter": 0,
                    "metrics": {"EPS": 1.0},
                },
            ],
        },
    )
    assert financial.status_code == 200, financial.text
    body = financial.json()
    assert body["definitions_upserted"] == 1 and body["created"] == 1
    assert body["skipped"] == 1 and body["metrics_written"] == 2
    resend = _request(
        client,
        "POST",
        "/api/collector/financial-indicators",
        {
            "batch_id": "batch-fin-02",
            "items": [
                {
                    "symbol": "FPT",
                    "fiscal_year": 2025,
                    "fiscal_quarter": 0,
                    "metrics": {"EPS": 5.3},
                }
            ],
        },
    ).json()
    assert resend["updated"] == 1 and resend["created"] == 0
    db = factory()
    try:
        metric_count = db.execute(
            text(
                "SELECT COUNT(*) FROM stock_financial_metrics "
                "WHERE symbol = 'FPT' AND fiscal_year = 2025"
            )
        ).scalar()
        eps = db.execute(
            text(
                "SELECT metric_value FROM stock_financial_metrics "
                "WHERE symbol = 'FPT' AND metric_code = 'EPS'"
            )
        ).scalar()
        definition = db.execute(
            text("SELECT code FROM financial_metric_definitions WHERE code = 'EPS'")
        ).scalar()
    finally:
        db.close()
    assert int(metric_count) == 2
    assert abs(float(eps) - 5.3) < 1e-6
    assert definition == "EPS"

    bad = _request(
        client,
        "POST",
        "/api/collector/financial-indicators",
        {
            "batch_id": "batch-fin-03",
            "items": [
                {"symbol": "FPT", "fiscal_year": 2025, "fiscal_quarter": 0, "metrics": {}}
            ],
            "sql": "DROP TABLE stocks",
        },
    )
    assert bad.status_code == 422


def test_schedule_priority_window_and_fair_symbol_rotation(api_client, settings_env):
    _client, factory = api_client
    _enable(
        settings_env,
        COLLECTOR_PRICES_SYMBOLS_PER_JOB=2,
        COLLECTOR_PRICES_INTERVAL_MINUTES=5,
        COLLECTOR_NEWS_JOB_ENABLED="false",
        COLLECTOR_EVENTS_JOB_ENABLED="false",
        COLLECTOR_COMPANY_PROFILE_JOB_ENABLED="false",
        COLLECTOR_FINANCIAL_JOB_ENABLED="false",
    )
    _seed_credential(factory, COLLECTOR_ID)
    db = factory()
    try:
        db.execute(
            text(
                "INSERT OR IGNORE INTO stocks (symbol, name, exchange) VALUES "
                "('FPT', 'FPT', 'HOSE'), ('VNM', 'Vinamilk', 'HOSE'), "
                "('MWG', 'MWG', 'HOSE')"
            )
        )
        db.commit()
        t0 = datetime(2026, 12, 21, 3, 0, 0)  # Thứ 2, 10:00 giờ VN
        assert service.ensure_due_jobs(db, now=t0) == 1
        first = service.claim_job(
            db, COLLECTOR_ID, ["prices"], now=t0, auto_create=False
        )
        assert first is not None and first["priority"] == 10
        first_symbols = first["payload"]["symbols"]
        assert len(first_symbols) == 2 and first["payload"]["total_symbols"] == 3
        done = service.complete_job(
            db,
            COLLECTOR_ID,
            first["job_id"],
            JobResultRequest(status="success", lease_token=first["lease_token"]),
            now=t0 + timedelta(seconds=10),
        )
        assert done["status"] == "done"
        # Job kế tiếp luân phiên offset ⇒ mã còn lại (không bỏ sót mã ngoài giới hạn).
        assert service.ensure_due_jobs(db, now=t0 + timedelta(minutes=6)) >= 1
        second = service.claim_job(
            db,
            COLLECTOR_ID,
            ["prices"],
            now=t0 + timedelta(minutes=6),
            auto_create=False,
        )
        assert second is not None
        second_symbols = second["payload"]["symbols"]
        assert second["payload"]["chunk_index"] == 1
        assert set(first_symbols) | set(second_symbols) == {"FPT", "VNM", "MWG"}
        service.complete_job(
            db,
            COLLECTOR_ID,
            second["job_id"],
            JobResultRequest(status="success", lease_token=second["lease_token"]),
            now=t0 + timedelta(minutes=6, seconds=10),
        )

        # Khung giờ + ngày giao dịch: ngoài khung / cuối tuần không tạo job.
        service.upsert_task_schedule(
            db,
            task_name="prices",
            enabled=True,
            interval_minutes=5,
            priority=10,
            window_start="09:00",
            window_end="11:30",
            business_days_only=True,
            symbol_limit=2,
            batch_size=100,
            updated_by="test",
            now=t0,
        )
        saturday = datetime(2026, 12, 19, 3, 0, 0)
        assert service.ensure_due_jobs(db, now=saturday) == 0
        after_hours = datetime(2026, 12, 21, 16, 0, 0)  # 23:00 giờ VN
        assert service.ensure_due_jobs(db, now=after_hours) == 0
    finally:
        db.close()


def test_retention_prunes_only_operational_tables(api_client, settings_env):
    _client, factory = api_client
    _enable(settings_env, COLLECTOR_JOB_RETENTION_DAYS=7, COLLECTOR_RESULT_RETENTION_DAYS=7)
    _seed_credential(factory, COLLECTOR_ID)
    _seed_stocks(factory)
    now = datetime(2026, 12, 19, 3, 0, 0)
    old = now - timedelta(days=30)
    db = factory()
    try:
        db.execute(
            text(
                "INSERT INTO collector_jobs (job_type, status, attempts, "
                "max_attempts, created_at, updated_at, finished_at) VALUES "
                "('news', 'done', 1, 3, :old, :old, :old), "
                "('news', 'done', 1, 3, :now, :now, :now)"
            ),
            {"old": old, "now": now},
        )
        db.execute(
            text(
                "INSERT INTO collector_sync_results (job_id, collector_id, "
                "job_type, status, records_affected, failed, created_at) VALUES "
                "(1, :cid, 'news', 'success', 1, 0, :old), "
                "(2, :cid, 'news', 'success', 1, 0, :now)"
            ),
            {"cid": COLLECTOR_ID, "old": old, "now": now},
        )
        db.execute(
            text(
                "INSERT INTO collector_request_nonces (collector_id, nonce, "
                "created_at, expires_at) VALUES (:cid, 'oldnonce', :old, :old), "
                "(:cid, 'newnonce', :now, :future)"
            ),
            {"cid": COLLECTOR_ID, "old": old, "now": now, "future": now + timedelta(hours=1)},
        )
        db.commit()
        pruned = service.prune_collector_operations(db, now=now)
        assert pruned["jobs_deleted"] == 1
        assert pruned["results_deleted"] == 1
        assert pruned["nonces_deleted"] == 1
        assert db.execute(text("SELECT COUNT(*) FROM collector_jobs")).scalar() == 1
        assert (
            db.execute(text("SELECT COUNT(*) FROM collector_sync_results")).scalar()
            == 1
        )
        assert db.execute(text("SELECT COUNT(*) FROM stocks")).scalar() == 2
    finally:
        db.close()

