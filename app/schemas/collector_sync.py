"""Schema cho Remote Sync Worker (ADMIN05C — VPS Collector qua HTTPS + HMAC).

Toàn bộ model dùng ``extra="forbid"`` và giới hạn kích thước để không nhận
payload lạ từ Internet (endpoint nằm sau ``COLLECTOR_API_ENABLED`` + HMAC).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_SYMBOL_LEN = 20
MAX_ITEMS_PER_RESULT = 2000


class WorkerResources(BaseModel):
    """Số liệu tài nguyên thật của VPS Collector (512 MB)."""

    model_config = ConfigDict(extra="forbid")

    cpu_percent: float | None = Field(default=None, ge=0, le=100)
    memory_percent: float | None = Field(default=None, ge=0, le=100)
    mem_used_bytes: int | None = Field(default=None, ge=0)
    mem_total_bytes: int | None = Field(default=None, ge=0)
    disk_percent: float | None = Field(default=None, ge=0, le=100)
    disk_free_bytes: int | None = Field(default=None, ge=0)
    disk_total_bytes: int | None = Field(default=None, ge=0)
    load_avg_1m: float | None = Field(default=None, ge=0, le=1000)


class WorkerOutboxStats(BaseModel):
    """Trạng thái SQLite outbox (hàng đợi kết quả/ dữ liệu chưa gửi)."""

    model_config = ConfigDict(extra="forbid")

    pending: int = Field(default=0, ge=0, le=1_000_000)
    bytes: int = Field(default=0, ge=0, le=1_000_000_000)
    dead: int = Field(default=0, ge=0, le=1_000_000)


class SyncWorkerRegisterRequest(BaseModel):
    """Worker đăng ký (hoặc cập nhật) danh tính + capability."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=100)
    version: str | None = Field(default=None, max_length=32)
    platform: str | None = Field(default=None, max_length=32)
    capabilities: list[str] = Field(default_factory=list, max_length=32)
    max_concurrent: int = Field(default=1, ge=1, le=4)
    resources: WorkerResources | None = None
    outbox: WorkerOutboxStats | None = None


class SyncWorkerHeartbeatRequest(BaseModel):
    """Heartbeat định kỳ: trạng thái + tài nguyên + outbox."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["IDLE", "BUSY", "ONLINE"] | None = None
    current_job_id: int | None = Field(default=None, ge=1)
    resources: WorkerResources | None = None
    outbox: WorkerOutboxStats | None = None
    last_error: str | None = Field(default=None, max_length=255)


class SyncWorkerClaimRequest(BaseModel):
    """Yêu cầu nhận job: capability + hạn lease."""

    model_config = ConfigDict(extra="forbid")

    capabilities: list[str] = Field(default_factory=list, max_length=32)
    lease_seconds: int = Field(default=120, ge=30, le=3600)
    max_concurrent: int = Field(default=1, ge=1, le=4)


class SyncWorkerLeaseRequest(BaseModel):
    """Gia hạn lease (renew) cho job đang chạy."""

    model_config = ConfigDict(extra="forbid")

    lease_token: str = Field(min_length=8, max_length=64)
    lease_seconds: int | None = Field(default=None, ge=30, le=3600)


class SyncWorkerItemProgress(BaseModel):
    """Tiến độ 1 đơn vị (mã) — tuỳ chọn."""

    model_config = ConfigDict(extra="forbid")

    item_key: str = Field(min_length=1, max_length=64)
    status: Literal["RUNNING", "PENDING"] = "RUNNING"
    message: str | None = Field(default=None, max_length=255)


class SyncWorkerProgressRequest(BaseModel):
    """Báo tiến độ job + nhận cờ hủy từ Admin."""

    model_config = ConfigDict(extra="forbid")

    lease_token: str = Field(min_length=8, max_length=64)
    stage: str | None = Field(default=None, max_length=100)
    current: int = Field(default=0, ge=0)
    total: int = Field(default=0, ge=0)
    message: str | None = Field(default=None, max_length=255)
    checkpoint: dict[str, Any] | None = None
    items: list[SyncWorkerItemProgress] = Field(default_factory=list, max_length=500)


class SyncWorkerItemResult(BaseModel):
    """Kết quả 1 đơn vị do worker báo về."""

    model_config = ConfigDict(extra="forbid")

    item_key: str = Field(min_length=1, max_length=64)
    status: Literal["SUCCESS", "FAILED", "SKIPPED", "CANCELLED"]
    records_updated: int = Field(default=0, ge=0, le=10_000_000)
    source_code: str | None = Field(default=None, max_length=40)
    message: str | None = Field(default=None, max_length=255)
    error_detail: str | None = Field(default=None, max_length=500)
    attempts: int = Field(default=1, ge=0, le=100)


class SyncWorkerResultRequest(BaseModel):
    """Kết quả cuối của job (idempotent theo lease token)."""

    model_config = ConfigDict(extra="forbid")

    lease_token: str = Field(min_length=8, max_length=64)
    status: Literal["success", "partial", "failed", "cancelled"] = "success"
    message: str | None = Field(default=None, max_length=500)
    items: list[SyncWorkerItemResult] = Field(
        default_factory=list, max_length=MAX_ITEMS_PER_RESULT
    )
    duration_ms: int | None = Field(default=None, ge=0)
    records_affected: int | None = Field(default=None, ge=0)
    outbox: WorkerOutboxStats | None = None
    resources: WorkerResources | None = None


__all__ = [
    "MAX_ITEMS_PER_RESULT",
    "SyncWorkerClaimRequest",
    "SyncWorkerHeartbeatRequest",
    "SyncWorkerItemProgress",
    "SyncWorkerItemResult",
    "SyncWorkerLeaseRequest",
    "SyncWorkerProgressRequest",
    "SyncWorkerRegisterRequest",
    "SyncWorkerResultRequest",
    "WorkerOutboxStats",
    "WorkerResources",
]
