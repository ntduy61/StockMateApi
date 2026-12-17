"""Kiểm thử lock cron & job runner (Phase 02D / Task 09)."""

from __future__ import annotations

import contextlib
import json

import pytest

from app.core.job_lock import JobLock, JobLockError
from app.scripts import job_runner


def test_file_lock_blocks_second_instance(tmp_path):
    first = JobLock(tmp_path, "sync_prices")
    second = JobLock(tmp_path, "sync_prices")
    assert first.acquire() is True
    try:
        assert second.acquire() is False
        with pytest.raises(JobLockError):
            with second:
                pass
    finally:
        first.release()
    assert second.acquire() is True
    second.release()


def test_file_lock_released_even_when_job_raises(tmp_path):
    lock = JobLock(tmp_path, "job")
    with pytest.raises(RuntimeError):
        with lock:
            raise RuntimeError("boom")
    assert lock.acquired is False
    again = JobLock(tmp_path, "job")
    assert again.acquire() is True
    again.release()


def test_job_runner_skips_when_lock_held(tmp_path, monkeypatch):
    monkeypatch.setattr(job_runner, "sync_run", lambda *a, **k: contextlib.nullcontext())
    holder = JobLock(tmp_path, "cleanup_sessions")
    assert holder.acquire()
    try:
        exit_code = job_runner.main(
            [
                "cleanup_sessions",
                "--lock-dir",
                str(tmp_path),
                "--dry-run",
                "--json",
            ]
        )
        assert exit_code == job_runner.EXIT_SKIPPED_LOCKED
    finally:
        holder.release()


def test_job_runner_rejects_dry_run_for_unsupported_job(tmp_path):
    exit_code = job_runner.main(
        ["sync_prices", "--lock-dir", str(tmp_path), "--dry-run"]
    )
    assert exit_code == job_runner.EXIT_TIMEOUT_OR_CONFIG


def test_job_runner_success_and_failure_exit_codes(tmp_path, monkeypatch):
    class Reporter:
        def set(self, **kwargs):
            pass

    @contextlib.contextmanager
    def fake_sync_run(*args, **kwargs):
        yield Reporter()

    monkeypatch.setattr(job_runner, "sync_run", fake_sync_run)
    monkeypatch.setitem(
        job_runner.JOBS,
        "cleanup_sessions",
        lambda dry_run=False: {"records_affected": 3, "exit_code": 0},
    )
    assert (
        job_runner.main(
            ["cleanup_sessions", "--lock-dir", str(tmp_path), "--json"]
        )
        == job_runner.EXIT_OK
    )

    def failing(dry_run=False):
        raise RuntimeError("boom")

    monkeypatch.setitem(job_runner.JOBS, "cleanup_sessions", failing)
    assert (
        job_runner.main(["cleanup_sessions", "--lock-dir", str(tmp_path)])
        == job_runner.EXIT_FAILED
    )
