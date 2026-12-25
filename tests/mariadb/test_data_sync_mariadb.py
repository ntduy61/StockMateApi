"""MariaDB thật — ADMIN05B Data Sync: claim nguyên tử, chống trùng, scheduler, prune.

Chạy trên database test (guard loopback + prefix test). Dùng provider giả —
không gọi mạng. Mọi SQL tương thích MariaDB 10.1.48.
"""

from __future__ import annotations

import threading
from datetime import datetime

import pytest
from sqlalchemy import text

from app.services import data_sources, sync_engine, sync_jobs, sync_scheduler
from app.services.admin_common import AdminActionError
from app.services.data_providers import ItemOutcome, register_provider, reset_registry
from app.services.data_providers.base import BaseDataProvider

pytestmark = pytest.mark.mariadb


class FakeProvider(BaseDataProvider):
    def __init__(self, code: str, capabilities: tuple[str, ...]):
        self.code = code
        self.capabilities = capabilities
        self.calls: list[tuple[str, str]] = []

    def sync_symbol(self, db, *, job_type, symbol, options=None):
        self.calls.append((job_type, symbol))
        if symbol == "CCC":
            return ItemOutcome(status="failed", message="Nguồn lỗi thử", source_code=self.code)
        return ItemOutcome(status="success", records_updated=1, source_code=self.code)

    def sync_dataset(self, db, *, job_type, options=None, progress=None, should_cancel=None):
        return ItemOutcome(status="success", records_updated=1, source_code=self.code)


@pytest.fixture(autouse=True)
def _providers():
    reset_registry()
    yield
    reset_registry()


def _create_job(session_factory, **kwargs):
    db = session_factory()
    try:
        return sync_jobs.create_job(db, **kwargs)
    finally:
        db.close()


def test_two_workers_claim_concurrently_only_one_wins(maria_session_factory, seed_stocks):
    job = _create_job(
        maria_session_factory,
        job_type="prices",
        source_code="cafef",
        scope_type="symbol",
        symbols=["AAA"],
        options={"retries": 0, "delay_ms": 0},
    )
    barrier = threading.Barrier(4)
    claims: list[dict | None] = []
    errors: list[str] = []

    def _worker(name: str) -> None:
        db = maria_session_factory()
        try:
            barrier.wait(timeout=10)
            claims.append(
                sync_jobs.claim_job(db, worker_id=name, lease_seconds=120, max_concurrent=5)
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(type(exc).__name__)
        finally:
            db.close()

    threads = [threading.Thread(target=_worker, args=(f"w{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, errors
    claimed = [item for item in claims if item is not None]
    assert len(claimed) == 1
    assert claimed[0]["job_id"] == job["id"]

    db = maria_session_factory()
    try:
        detail = sync_jobs.get_job_detail(db, job["id"])
        assert detail["status"] == "RUNNING"
        assert str(detail["worker_id"]).startswith("w")
        assert detail["lease_expires_at"] is not None
    finally:
        db.close()


def test_duplicate_active_job_blocked_and_released(maria_session_factory, seed_stocks):
    first = _create_job(
        maria_session_factory,
        job_type="prices",
        source_code="cafef",
        scope_type="symbol",
        symbols=["AAA"],
    )
    with pytest.raises(AdminActionError) as exc_info:
        _create_job(
            maria_session_factory,
            job_type="prices",
            source_code="cafef",
            scope_type="symbol",
            symbols=["AAA"],
        )
    assert exc_info.value.status_code == 409

    db = maria_session_factory()
    try:
        class _Admin:
            id = 1
            username = "mig_admin"

        sync_jobs.cancel_job(db, admin=_Admin(), job_id=first["id"])
        released = sync_jobs.create_job(
            db,
            job_type="prices",
            source_code="cafef",
            scope_type="symbol",
            symbols=["AAA"],
        )
        assert released["status"] == "PENDING" and released["id"] != first["id"]
    finally:
        db.close()

def test_engine_execute_mariadb_and_prune_cascade(maria_session_factory, seed_stocks):
    provider = FakeProvider("cafef", ("prices", "company_profile"))
    register_provider(provider)
    job = _create_job(
        maria_session_factory,
        job_type="prices",
        source_code="cafef",
        scope_type="symbols",
        symbols=["AAA", "BBB", "CCC"],
        options={"retries": 0, "delay_ms": 0},
    )
    db = maria_session_factory()
    try:
        claim = sync_jobs.claim_job(db, worker_id="maria-w", lease_seconds=120)
    finally:
        db.close()
    assert claim is not None and claim["job_id"] == job["id"]
    final_status = sync_engine.execute_job(
        maria_session_factory, job["id"], "maria-w", claim["lease_token"], sleep_fn=lambda _s: None
    )
    assert final_status == "PARTIAL_SUCCESS"
    db = maria_session_factory()
    try:
        detail = sync_jobs.get_job_detail(db, job["id"])
        assert detail["processed_items"] == 3
        assert detail["success_items"] == 2 and detail["failed_items"] == 1
        assert float(detail["progress_percent"]) == 100
        logs = sync_jobs.list_job_logs(db, job["id"])["logs"]
        assert any("CCC" in entry["message"] for entry in logs)
        items = sync_jobs.list_job_items(db, job["id"], status="FAILED")
        assert items["total"] == 1 and items["items"][0]["symbol"] == "CCC"
        db.execute(
            text("UPDATE sync_jobs SET finished_at = :old WHERE id = :id"),
            {"old": datetime(2020, 1, 1), "id": job["id"]},
        )
        db.commit()
        pruned = sync_jobs.prune_history(db, now=datetime(2026, 12, 19))
        assert pruned["deleted_jobs"] == 1
        assert int(
            db.execute(
                text("SELECT COUNT(*) FROM sync_jobs WHERE id = :id"), {"id": job["id"]}
            ).scalar()
        ) == 0
        assert int(
            db.execute(
                text("SELECT COUNT(*) FROM sync_job_items WHERE job_id = :id"),
                {"id": job["id"]},
            ).scalar()
        ) == 0
        assert int(
            db.execute(
                text("SELECT COUNT(*) FROM sync_job_logs WHERE job_id = :id"),
                {"id": job["id"]},
            ).scalar()
        ) == 0
    finally:
        db.close()


def test_scheduler_due_creates_single_job_on_mariadb(maria_session_factory, seed_stocks):
    due_time = datetime(2026, 12, 19, 3, 0, 0)
    db = maria_session_factory()
    try:
        data_sources.ensure_seeded(db)
        db.execute(
            text(
                "INSERT INTO sync_schedules (name, job_type, source_code, scope_type, scope_value, "
                "params, cron_expression, timezone, enabled, priority, next_run_at, created_at) "
                "VALUES ('Lịch giá', 'prices', 'cafef', 'symbol', 'AAA', :params, '*/5 * * * *', "
                "'Asia/Ho_Chi_Minh', 1, 100, :due, :now)"
            ),
            {
                "params": '{"only_new":true,"force_resync":false,"delay_ms":0,"retries":0,'
                '"timeout_seconds":1800,"priority":100}',
                "due": datetime(2026, 12, 19, 2, 55, 0),
                "now": due_time,
            },
        )
        db.commit()
        first = sync_scheduler.run_due_schedules(db, now=due_time)
        assert len(first) == 1 and first[0]["status"] == "CREATED"
        assert sync_scheduler.run_due_schedules(db, now=due_time) == []
        assert int(db.execute(text("SELECT COUNT(*) FROM sync_jobs")).scalar()) == 1
        schedule = db.execute(
            text("SELECT next_run_at, last_job_id, last_status FROM sync_schedules LIMIT 1")
        ).mappings().first()
        assert schedule["last_job_id"] is not None and schedule["last_status"] == "PENDING"
        assert schedule["next_run_at"] > due_time
    finally:
        db.close()
