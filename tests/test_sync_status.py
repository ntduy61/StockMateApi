"""Kiểm thử ghi sync_logs (Phase 02D / Task 08/15)."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.services.sync_status import last_successful_sync, sync_run


def test_sync_run_records_success(api_client):
    _client, factory = api_client
    with sync_run("sync_prices", session_factory=factory) as reporter:
        reporter.set(records=12, failed=1)

    db = factory()
    try:
        row = db.execute(
            text("SELECT task_name, status, records_affected, error_message FROM sync_logs")
        ).mappings().one()
    finally:
        db.close()
    assert row["status"] == "success"
    assert row["records_affected"] == 12
    assert "failed_items=1" in row["error_message"]


def test_sync_run_records_failure_and_reraises(api_client):
    _client, factory = api_client
    with pytest.raises(RuntimeError):
        with sync_run("sync_news", session_factory=factory):
            raise RuntimeError("upstream down")

    db = factory()
    try:
        row = db.execute(
            text("SELECT status, error_message FROM sync_logs")
        ).mappings().one()
        assert row["status"] == "failed"
        assert "RuntimeError" in row["error_message"]
        assert last_successful_sync(db, "sync_news") is None
    finally:
        db.close()
