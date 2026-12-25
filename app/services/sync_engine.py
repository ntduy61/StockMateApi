"""Thực thi 1 job đồng bộ (ADMIN05B.3 — phần worker; siết lại ở ADMIN05C).

Tách khỏi CLI để test in-process. Nguyên tắc:

- **Không giữ transaction DB** khi gọi nguồn: mỗi lần gọi provider dùng session
  riêng, mở/đóng trong phạm vi 1 đơn vị; cập nhật tiến độ là transaction ngắn.
- **Retry + exponential backoff** cho từng đơn vị; **fallback** sang nguồn dự
  phòng đã bật khi nguồn chính thất bại; ghi nhận nguồn thực tế đã dùng.
- **Hủy an toàn** giữa các đơn vị (không kill process, không cắt ngang 1 request).
- **Timeout** theo ``timeout_seconds`` của job; quá hạn ⇒ dừng giữa các đơn vị.
- **ADMIN05C**: checkpoint hợp tác (``sync_control.SyncCheckpoint``) gia hạn
  lease + kiểm tra hủy/timeout ngay giữa 1 đơn vị dài (script gọi ``tick()``);
  **fencing token** chống kết quả của lease cũ ghi đè; job nội bộ
  (``data_quality_check``) chạy cùng engine.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services import data_sources, sync_control, sync_jobs, sync_workers
from app.services import data_sync_catalog as catalog
from app.services.data_providers import ItemOutcome, get_provider
from app.services.data_sync_common import parse_json_dict, to_int, utcnow

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]
_OUTCOME_TO_ITEM = {
    "success": catalog.ITEM_SUCCESS,
    "skipped": catalog.ITEM_SKIPPED,
    "failed": catalog.ITEM_FAILED,
}
#: Kết quả trả về của ``execute_job`` khi worker mất lease giữa lúc chạy.
LEASE_LOST = "LEASE_LOST"


def _cancel_pending_items(db: Session, job_id: int, message: str) -> None:
    db.execute(
        text(
            "UPDATE sync_job_items SET status = 'CANCELLED', message = :msg, "
            "updated_at = :now WHERE job_id = :id AND status = 'PENDING'"
        ),
        {"msg": message[:255], "now": utcnow(), "id": int(job_id)},
    )
    db.commit()


def _cancel_requested(session_factory: SessionFactory, job_id: int) -> bool:
    probe = session_factory()
    try:
        value = probe.execute(
            text("SELECT cancel_requested FROM sync_jobs WHERE id = :id"),
            {"id": int(job_id)},
        ).scalar()
        return bool(to_int(value))
    except Exception:  # noqa: BLE001 — không chặn xử lý nếu đọc cờ lỗi
        return False
    finally:
        probe.close()


def _call_provider(
    session_factory: SessionFactory,
    *,
    provider: Any,
    source_code: str,
    job_type: str,
    granularity: str,
    symbol: str | None,
    options: dict[str, Any],
    job_id: int,
    checkpoint: sync_control.SyncCheckpoint | None = None,
) -> ItemOutcome:
    """Gọi nguồn bằng session riêng (không giữ transaction khi gọi ngoài)."""
    pdb = session_factory()
    try:
        if granularity == catalog.GRANULARITY_DATASET:
            should_cancel: Callable[[], bool] | None = None
            if checkpoint is not None:
                def should_cancel() -> bool:  # noqa: ANN001 — truyền vào provider
                    checkpoint.tick(force=True)
                    return False

            with sync_control.install_checkpoint(checkpoint):
                return provider.sync_dataset(
                    pdb,
                    job_type=job_type,
                    options=options,
                    progress=None,
                    should_cancel=should_cancel,
                )
        with sync_control.install_checkpoint(checkpoint):
            return provider.sync_symbol(
                pdb, job_type=job_type, symbol=str(symbol or ""), options=options
            )
    except sync_control.LeaseLost as exc:
        return ItemOutcome(
            status="failed",
            message=str(exc)[:255] or "Mất lease",
            source_code=source_code,
            meta={"abort": LEASE_LOST},
        )
    except sync_control.JobCancelled as exc:
        return ItemOutcome(
            status="skipped",
            message=str(exc)[:255] or "Đã hủy theo yêu cầu quản trị viên",
            source_code=source_code,
            meta={"abort": "cancel"},
        )
    except sync_control.JobTimeout as exc:
        return ItemOutcome(
            status="failed",
            message=str(exc)[:255] or "Vượt quá thời gian xử lý",
            source_code=source_code,
            meta={"abort": "timeout"},
        )
    except Exception as exc:  # noqa: BLE001 — message an toàn cho Admin
        try:
            pdb.rollback()
        except Exception:  # noqa: BLE001
            pass
        return ItemOutcome(
            status="failed",
            message=f"Nguồn {source_code} lỗi ({type(exc).__name__}).",
            error_detail=str(exc)[:500],
            source_code=source_code,
        )
    finally:
        try:
            pdb.close()
        except Exception:  # noqa: BLE001
            pass

def _record_source_request(session_factory: SessionFactory, source_code: str, *, failed: bool) -> None:
    try:
        rdb = session_factory()
        try:
            data_sources.record_source_request(rdb, source_code, failed=failed)
        finally:
            rdb.close()
    except Exception:  # noqa: BLE001 — thống kê lỗi không ảnh hưởng job
        pass


def _execute_item(
    session_factory: SessionFactory,
    *,
    job_id: int,
    job_type: str,
    granularity: str,
    symbol: str | None,
    chain: list[str],
    options: dict[str, Any],
    retries: int,
    sleep_fn: Callable[[float], None],
    backoff_base: float,
    cancel_check: Callable[[], bool] | None = None,
    checkpoint: sync_control.SyncCheckpoint | None = None,
) -> tuple[ItemOutcome, int]:
    """Thử nguồn chính (có retry + backoff) rồi fallback nguồn dự phòng đã bật."""
    attempts = 0
    last_outcome = ItemOutcome(
        status="failed",
        message="Không có nguồn dữ liệu khả dụng cho loại dữ liệu này.",
        source_code="",
    )
    fallbacks: list[str] = []
    for source_index, source in enumerate(chain):
        provider = get_provider(source)
        if provider is None or not provider.supports(job_type):
            continue
        if source_index > 0:
            fallbacks.append(source)
        for attempt in range(retries + 1):
            if cancel_check is not None and cancel_check():
                return (
                    ItemOutcome(
                        status="skipped",
                        message="Đã yêu cầu dừng — bỏ qua đơn vị còn lại.",
                        source_code=source,
                        meta={"abort": "cancel"},
                    ),
                    attempts,
                )
            attempts += 1
            outcome = _call_provider(
                session_factory,
                provider=provider,
                source_code=source,
                job_type=job_type,
                granularity=granularity,
                symbol=symbol,
                options=options,
                job_id=job_id,
                checkpoint=checkpoint,
            )
            if not outcome.source_code:
                outcome.source_code = source
            _record_source_request(session_factory, source, failed=not outcome.ok)
            outcome.meta["fallbacks"] = list(fallbacks)
            if outcome.ok:
                return outcome, attempts
            last_outcome = outcome
            # Hủy/timeout/mất lease: KHÔNG retry, KHÔNG fallback sang nguồn khác.
            if outcome.meta.get("abort"):
                return outcome, attempts
            if attempt < retries:
                backoff = min(30.0, max(0.0, backoff_base) * (2 ** attempt))
                if backoff > 0:
                    sleep_fn(backoff)
    last_outcome.meta["fallbacks"] = fallbacks
    return last_outcome, attempts


def execute_job(
    session_factory: SessionFactory,
    job_id: int,
    worker_id: str,
    lease_token: str,
    *,
    now_fn: Callable[[], datetime] = utcnow,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    settings_obj: Any | None = None,
) -> str:
    """Chạy toàn bộ các đơn vị PENDING của 1 job đã được claim.

    Trả về trạng thái cuối (``SUCCESS`` / ``PARTIAL_SUCCESS`` / ``FAILED`` /
    ``CANCELLED``) hoặc ``LEASE_LOST`` nếu worker không còn giữ lease.
    """
    settings = settings_obj or get_settings()
    db = session_factory()
    try:
        job_row = db.execute(
            text(
                "SELECT id, job_type, source_code, status, worker_id, lease_token, params "
                "FROM sync_jobs WHERE id = :id"
            ),
            {"id": int(job_id)},
        ).mappings().first()
        if job_row is None:
            return "MISSING"
        job = dict(job_row)
        if (
            str(job["status"]) not in (catalog.STATUS_RUNNING, catalog.STATUS_CANCEL_REQUESTED)
            or str(job.get("worker_id") or "") != worker_id
            or str(job.get("lease_token") or "") != lease_token
        ):
            return str(job["status"])
        job_type = str(job["job_type"])
        meta = catalog.job_meta(job_type) or {}
        is_system_job = catalog.is_system_job(job_type)
        granularity = str(meta.get("granularity") or catalog.GRANULARITY_DATASET)
        options = parse_json_dict(job.get("params"))
        retries = max(0, to_int(options.get("retries"), int(settings.SYNC_JOB_MAX_RETRIES)))
        delay_ms = max(0, to_int(options.get("delay_ms"), int(settings.SYNC_DEFAULT_DELAY_MS)))
        timeout_seconds = max(
            catalog.MIN_TIMEOUT_SECONDS,
            to_int(options.get("timeout_seconds"), int(settings.SYNC_JOB_TIMEOUT_SECONDS)),
        )
        deadline = clock() + timeout_seconds
        backoff_base = float(settings.SYNC_JOB_RETRY_BACKOFF_SECONDS)
        chain = (
            []
            if is_system_job
            else data_sources.resolve_source_chain(db, job_type, str(job["source_code"]))
        )
        items = [
            dict(row)
            for row in db.execute(
                text(
                    "SELECT id, item_key, symbol FROM sync_job_items "
                    "WHERE job_id = :id AND status = 'PENDING' ORDER BY id"
                ),
                {"id": int(job_id)},
            ).mappings().all()
        ]
    finally:
        db.close()

    if not items:
        db = session_factory()
        try:
            return _finalize(db, job_id, worker_id, lease_token=lease_token)
        finally:
            db.close()

    db = session_factory()
    try:
        if not chain and not is_system_job:
            sync_jobs.log_job(
                db, job_id, "ERROR", "Không có nguồn dữ liệu khả dụng cho loại dữ liệu này."
            )
            finished = sync_jobs.finish_job(
                db,
                job_id=job_id,
                status=catalog.STATUS_FAILED,
                error_message="Không có nguồn dữ liệu khả dụng (nguồn đang tắt hoặc chưa tích hợp).",
                now=now_fn(),
                lease_token=lease_token,
            )
            if finished is None:
                return LEASE_LOST
            sync_workers.increment_worker_counters(db, worker_id, success=False)
            return finished["status"]

        sync_jobs.log_job(
            db,
            job_id,
            "INFO",
            (
                f"Bắt đầu xử lý {len(items)} đơn vị — nguồn thử: {', '.join(chain)}."
                if chain
                else f"Bắt đầu chạy nghiệp vụ nội bộ ({catalog.job_type_label(job_type)})."
            ),
        )

        for index, item in enumerate(items):
            heartbeat = sync_jobs.heartbeat_job(
                db, job_id=job_id, worker_id=worker_id, lease_token=lease_token
            )
            if heartbeat is None:
                return LEASE_LOST
            if heartbeat.get("cancel_requested"):
                return _finish_cancelled(db, job_id, lease_token=lease_token)
            if clock() > deadline:
                return _finish_timeout(
                    db,
                    job_id,
                    timeout_seconds=timeout_seconds,
                    lease_token=lease_token,
                    now_fn=now_fn,
                )

            # Checkpoint dùng chung cho 1 đơn vị: gia hạn lease + đọc cờ hủy +
            # kiểm tra timeout ngay giữa lúc chạy (script dài gọi ``tick()``).
            checkpoint = sync_control.SyncCheckpoint(
                job_id=int(job_id),
                deadline=deadline,
                clock=clock,
                on_tick=_make_tick(session_factory, job_id, worker_id, lease_token),
            )
            label = item.get("symbol") or item["item_key"]
            sync_jobs.set_job_progress(
                db,
                job_id=job_id,
                worker_id=worker_id,
                lease_token=lease_token,
                message=f"Đang xử lý {label} ({index + 1}/{len(items)})",
                checkpoint={"done": index, "total": len(items), "current": label},
                item_id=int(item["id"]),
                now=now_fn(),
            )

            if is_system_job:
                outcome = _run_system_job(
                    session_factory, job_type=job_type, checkpoint=checkpoint, job_id=job_id
                )
                attempts = 1
            else:
                outcome, attempts = _execute_item(
                    session_factory,
                    job_id=job_id,
                    job_type=job_type,
                    granularity=granularity,
                    symbol=item.get("symbol"),
                    chain=chain,
                    options=options,
                    retries=retries,
                    sleep_fn=sleep_fn,
                    backoff_base=backoff_base,
                    cancel_check=lambda: _cancel_requested(session_factory, job_id),
                    checkpoint=checkpoint,
                )

            abort = outcome.meta.get("abort")
            if abort == LEASE_LOST:
                return LEASE_LOST
            if abort == "cancel":
                sync_jobs.log_job(
                    db, job_id, "WARNING", f"{label}: dừng giữa lúc chạy theo yêu cầu hủy."
                )
                return _finish_cancelled(db, job_id, lease_token=lease_token)
            if abort == "timeout":
                return _finish_timeout(
                    db,
                    job_id,
                    timeout_seconds=timeout_seconds,
                    lease_token=lease_token,
                    now_fn=now_fn,
                )

            item_status = _OUTCOME_TO_ITEM.get(outcome.status, catalog.ITEM_FAILED)
            recorded_attempts = min(attempts, (retries + 1) * max(1, len(chain))) if attempts else 1
            recorded = sync_jobs.record_item_result(
                db,
                job_id=job_id,
                item_id=int(item["id"]),
                status=item_status,
                records_updated=int(outcome.records_updated or 0),
                source_code=outcome.source_code or None,
                message=outcome.message,
                error_detail=outcome.error_detail,
                attempts=recorded_attempts,
                now=now_fn(),
                lease_token=lease_token,
            )
            if recorded is False:
                return LEASE_LOST
            fallbacks = outcome.meta.get("fallbacks") or []
            if item_status == catalog.ITEM_FAILED:
                sync_jobs.log_job(
                    db,
                    job_id,
                    "ERROR",
                    f"{label}: {outcome.message or 'Đồng bộ thất bại'}",
                    detail=outcome.error_detail or outcome.message,
                )
            elif fallbacks:
                sync_jobs.log_job(
                    db,
                    job_id,
                    "WARNING",
                    f"{label}: đã dùng nguồn dự phòng {outcome.source_code}.",
                )
            if index < len(items) - 1 and delay_ms > 0:
                sleep_fn(delay_ms / 1000.0)

        return _finalize(db, job_id, worker_id, lease_token=lease_token)
    except Exception as exc:  # noqa: BLE001 — không để worker chết vì 1 job
        db.rollback()
        logger.exception("Lỗi không mong đợi khi thực thi job %s", job_id)
        try:
            sync_jobs.log_job(
                db, job_id, "ERROR", f"Lỗi hệ thống khi chạy tác vụ: {type(exc).__name__}"
            )
            sync_jobs.finish_job(
                db,
                job_id=job_id,
                status=catalog.STATUS_FAILED,
                error_message=f"Lỗi hệ thống khi chạy tác vụ: {type(exc).__name__}",
                now=now_fn(),
                lease_token=lease_token,
            )
        except Exception:  # noqa: BLE001
            pass
        return catalog.STATUS_FAILED
    finally:
        db.close()


def _make_tick(
    session_factory: SessionFactory, job_id: int, worker_id: str, lease_token: str
) -> Callable[[], str | None]:
    """Callback cho checkpoint: gia hạn lease + đọc cờ hủy (session riêng)."""

    def _tick() -> str | None:
        probe = session_factory()
        try:
            result = sync_jobs.heartbeat_job(
                probe, job_id=int(job_id), worker_id=worker_id, lease_token=lease_token
            )
            if result is None:
                return "lease_lost"
            if result.get("cancel_requested"):
                return "cancel"
            return None
        except Exception:  # noqa: BLE001 — lỗi đọc cờ không làm dừng job
            return None
        finally:
            try:
                probe.close()
            except Exception:  # noqa: BLE001
                pass

    return _tick


def _run_system_job(
    session_factory: SessionFactory,
    *,
    job_type: str,
    checkpoint: sync_control.SyncCheckpoint,
    job_id: int,
) -> ItemOutcome:
    """Chạy nghiệp vụ nội bộ (không gọi nhà cung cấp dữ liệu)."""
    if job_type != "data_quality_check":
        return ItemOutcome(
            status="failed",
            message=f"Job nội bộ {job_type} chưa được hỗ trợ.",
            source_code="internal",
        )
    from app.services import sync_data_quality

    db = session_factory()
    try:
        result = sync_data_quality.run_data_quality_check(
            db, admin=None, should_cancel=checkpoint
        )
        found = int(result.get("total_found") or 0)
        return ItemOutcome(
            status="success",
            records_updated=found,
            message=f"Đã kiểm tra {len(result.get('checks') or [])} nhóm — {found} vấn đề.",
            source_code="internal",
        )
    except sync_control.JobAbort:
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return ItemOutcome(
            status="failed",
            message=f"Kiểm tra chất lượng lỗi ({type(exc).__name__}).",
            error_detail=str(exc)[:500],
            source_code="internal",
        )
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass


def _finish_cancelled(db: Session, job_id: int, *, lease_token: str) -> str:
    _cancel_pending_items(db, job_id, "Đã hủy theo yêu cầu quản trị viên")
    finished = sync_jobs.finish_job(
        db,
        job_id=job_id,
        status=catalog.STATUS_CANCELLED,
        error_message="Đã hủy theo yêu cầu quản trị viên.",
        lease_token=lease_token,
    )
    return str(finished["status"]) if finished else LEASE_LOST


def _finish_timeout(
    db: Session,
    job_id: int,
    *,
    timeout_seconds: int,
    lease_token: str,
    now_fn: Callable[[], datetime],
) -> str:
    _cancel_pending_items(db, job_id, "Hết thời gian xử lý")
    sync_jobs.log_job(db, job_id, "ERROR", f"Vượt quá thời gian xử lý ({timeout_seconds}s).")
    finished = sync_jobs.finish_job(
        db,
        job_id=job_id,
        status=catalog.STATUS_FAILED,
        error_message=f"Vượt quá thời gian xử lý ({timeout_seconds}s).",
        now=now_fn(),
        lease_token=lease_token,
    )
    return str(finished["status"]) if finished else LEASE_LOST


def _finalize(
    db: Session, job_id: int, worker_id: str, *, lease_token: str | None = None
) -> str:
    counts = db.execute(
        text(
            "SELECT SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed, "
            "SUM(CASE WHEN status IN ('SUCCESS', 'SKIPPED') THEN 1 ELSE 0 END) AS ok_count "
            "FROM sync_job_items WHERE job_id = :id"
        ),
        {"id": int(job_id)},
    ).mappings().first()
    failed = to_int(counts.get("failed") if counts else 0)
    ok_count = to_int(counts.get("ok_count") if counts else 0)
    if failed == 0:
        final_status = catalog.STATUS_SUCCESS
        error = None
    elif ok_count > 0:
        final_status = catalog.STATUS_PARTIAL_SUCCESS
        error = f"{failed} đơn vị thất bại."
    else:
        final_status = catalog.STATUS_FAILED
        error = f"Toàn bộ {failed} đơn vị thất bại."
    finished = sync_jobs.finish_job(
        db,
        job_id=job_id,
        status=final_status,
        error_message=error,
        lease_token=lease_token,
    )
    if finished is None:
        # Worker khác đã nhận job (lease cũ) ⇒ không chốt, không cộng counter.
        return LEASE_LOST
    sync_workers.increment_worker_counters(
        db,
        worker_id,
        success=final_status in (catalog.STATUS_SUCCESS, catalog.STATUS_PARTIAL_SUCCESS),
    )
    return str(finished["status"])


__all__ = ["LEASE_LOST", "execute_job"]
