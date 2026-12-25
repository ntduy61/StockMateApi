"""Schema request/response cho API Collector (ADMIN05A / TASK 02).

Mọi model dùng ``extra="forbid"`` ⇒ gửi trường lạ (ví dụ ``sql``, ``command``)
bị từ chối 422. Không endpoint nào nhận câu lệnh SQL/shell hay biểu thức thực thi.
"""

from __future__ import annotations

from datetime import datetime
import ipaddress
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_BATCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{5,63}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,119}$")
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,10}$")
_SYMBOL_LIST_RE = re.compile(r"^[A-Z0-9]{1,10}(,[A-Z0-9]{1,10}){0,14}$")
_FILE_TYPE_RE = re.compile(r"^[a-z]{2,10}$")
_JOB_TYPES = {
    "news",
    "prices",
    "company_profile",
    "events",
    "financial_indicators",
}
_EVENT_TYPE_RE = re.compile(r"^[A-Za-z0-9 _.,:/-]{1,100}$")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _validate_public_http_url(value: str) -> str:
    """Chỉ nhận URL ``http(s)://`` công khai — chặn ``file:``/``javascript:``/nội bộ."""
    raw = str(value or "").strip()
    if not raw or len(raw) > 1000:
        raise ValueError("URL không hợp lệ")
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError("URL phải dùng http hoặc https")
    if not parts.hostname or parts.username or parts.password:
        raise ValueError("URL thiếu host hoặc chứa credential")
    host = parts.hostname.lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise ValueError("Không nhận URL nội bộ")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        raise ValueError("Không nhận URL tới địa chỉ nội bộ")
    if " " in raw:
        raise ValueError("URL chứa khoảng trắng")
    return raw


class QueueInfo(StrictModel):
    pending: int = Field(default=0, ge=0, le=1_000_000)
    bytes: int = Field(default=0, ge=0, le=1_000_000_000)
    oldest_age_seconds: int = Field(default=0, ge=0, le=10_000_000)
    dead: int = Field(default=0, ge=0, le=1_000_000)


class ResourceInfo(StrictModel):
    """Số liệu tài nguyên thật của VPS collector (đo tại máy collector)."""

    cpu_percent: float | None = Field(default=None, ge=0, le=100)
    memory_percent: float | None = Field(default=None, ge=0, le=100)
    mem_used_bytes: int | None = Field(default=None, ge=0, le=10**15)
    mem_total_bytes: int | None = Field(default=None, ge=0, le=10**15)
    disk_percent: float | None = Field(default=None, ge=0, le=100)
    disk_free_bytes: int | None = Field(default=None, ge=0, le=10**15)
    disk_total_bytes: int | None = Field(default=None, ge=0, le=10**15)
    load_avg_1m: float | None = Field(default=None, ge=0, le=100_000)


class LastJobInfo(StrictModel):
    job_id: int | None = Field(default=None, ge=1)
    job_type: str | None = Field(default=None, max_length=32)
    status: str | None = Field(default=None, max_length=20)
    finished_at: datetime | None = None


class HeartbeatRequest(StrictModel):
    collector_version: str = Field(min_length=1, max_length=32)
    hostname: str | None = Field(default=None, max_length=128)
    uptime_seconds: int | None = Field(default=None, ge=0, le=10_000_000)
    queue: QueueInfo = Field(default_factory=QueueInfo)
    last_error: str | None = Field(default=None, max_length=255)
    last_job: LastJobInfo | None = None
    resources: ResourceInfo | None = None


class JobClaimRequest(StrictModel):
    job_types: list[str] = Field(min_length=1, max_length=5)
    lease_seconds: int | None = Field(default=None, ge=30, le=3600)

    @field_validator("job_types")
    @classmethod
    def _validate_types(cls, value: list[str]) -> list[str]:
        normalized = [str(item).strip().lower() for item in value]
        if any(item not in _JOB_TYPES for item in normalized):
            raise ValueError("job_type không được hỗ trợ")
        return list(dict.fromkeys(normalized))


class JobProgressRequest(StrictModel):
    """Tiến độ thực của job + lease token để xác thực đúng lần claim."""

    lease_token: str | None = Field(default=None, max_length=64)
    stage: str | None = Field(default=None, max_length=64)
    current: int = Field(default=0, ge=0, le=10_000_000)
    total: int = Field(default=0, ge=0, le=10_000_000)
    message: str | None = Field(default=None, max_length=255)


class JobResultRequest(StrictModel):
    status: Literal["success", "partial", "pending_delivery", "failed", "cancelled"]
    records_affected: int = Field(default=0, ge=0, le=10_000_000)
    failed: int = Field(default=0, ge=0, le=10_000_000)
    duration_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    message: str | None = Field(default=None, max_length=500)
    stats: dict[str, int | float | bool | str | None] | None = None
    lease_token: str | None = Field(default=None, max_length=64)

    @field_validator("stats")
    @classmethod
    def _limit_stats(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        if len(value) > 30:
            raise ValueError("stats có quá nhiều trường")
        for key, item in value.items():
            if len(str(key)) > 50:
                raise ValueError("tên trường stats quá dài")
            if isinstance(item, str) and len(item) > 300:
                raise ValueError("giá trị stats quá dài")
        return value


class AttachmentIn(StrictModel):
    file_name: str = Field(min_length=1, max_length=255)
    file_url: str = Field(min_length=8, max_length=1000)
    file_type: str | None = Field(default=None, max_length=10)

    @field_validator("file_url")
    @classmethod
    def _validate_file_url(cls, value: str) -> str:
        return _validate_public_http_url(value)

    @field_validator("file_type")
    @classmethod
    def _validate_file_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip().lower()
        if not _FILE_TYPE_RE.match(normalized):
            raise ValueError("file_type không hợp lệ")
        return normalized


class NewsItemIn(StrictModel):
    source: str = Field(min_length=1, max_length=50)
    source_name: str | None = Field(default=None, max_length=255)
    source_url: str = Field(min_length=8, max_length=1000)
    title: str = Field(min_length=1, max_length=500)
    summary: str | None = Field(default=None, max_length=4000)
    content: str | None = Field(default=None, max_length=200_000)
    published_at: datetime | None = None
    stock_symbol: str | None = Field(default=None, max_length=20)
    content_type: str | None = Field(default=None, max_length=30)
    thumbnail_url: str | None = Field(default=None, max_length=1000)
    cafef_news_type: int | None = Field(default=None, ge=0, le=20)
    category_slug: str | None = Field(default=None, max_length=120)
    attachments: list[AttachmentIn] = Field(default_factory=list, max_length=20)

    @field_validator("source_url")
    @classmethod
    def _validate_source_url(cls, value: str) -> str:
        return _validate_public_http_url(value)

    @field_validator("thumbnail_url")
    @classmethod
    def _validate_thumbnail(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return _validate_public_http_url(value)

    @field_validator("stock_symbol")
    @classmethod
    def _validate_symbol(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = ",".join(
            part.strip().upper() for part in str(value).split(",") if part.strip()
        )
        if len(normalized) > 20 or not _SYMBOL_LIST_RE.match(normalized):
            raise ValueError("stock_symbol không hợp lệ")
        return normalized

    @field_validator("category_slug")
    @classmethod
    def _validate_category_slug(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        normalized = str(value).strip().lower()
        if not _SLUG_RE.match(normalized):
            raise ValueError("category_slug không hợp lệ")
        return normalized


class NewsBatchRequest(StrictModel):
    batch_id: str = Field(min_length=6, max_length=64)
    items: list[NewsItemIn] = Field(min_length=1, max_length=500)

    @field_validator("batch_id")
    @classmethod
    def _validate_batch_id(cls, value: str) -> str:
        normalized = str(value).strip()
        if not _BATCH_ID_RE.match(normalized):
            raise ValueError("batch_id không hợp lệ")
        return normalized


class PriceItemIn(StrictModel):
    symbol: str = Field(min_length=1, max_length=10)
    reference_price: float | None = Field(default=None, ge=0, le=1_000_000_000)
    current_price: float | None = Field(default=None, ge=0, le=1_000_000_000)
    change_percent: float | None = Field(default=None, ge=-1000, le=1000)
    #: Thời điểm dữ liệu theo chính nguồn (CafeF ``ThoiGian``) — phân biệt với
    #: thời điểm collector lấy (``fetched_at``); dùng chống ghi đè bằng giá cũ.
    source_time: datetime | None = None
    fetched_at: datetime | None = None

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, value: str) -> str:
        normalized = str(value).strip().upper()
        if not _SYMBOL_RE.match(normalized):
            raise ValueError("symbol không hợp lệ")
        return normalized

    @model_validator(mode="after")
    def _require_price(self) -> "PriceItemIn":
        if self.reference_price is None and self.current_price is None:
            raise ValueError("Cần ít nhất reference_price hoặc current_price")
        return self


class PriceBatchRequest(StrictModel):
    batch_id: str = Field(min_length=6, max_length=64)
    prices: list[PriceItemIn] = Field(min_length=1, max_length=5000)

    @field_validator("batch_id")
    @classmethod
    def _validate_batch_id(cls, value: str) -> str:
        normalized = str(value).strip()
        if not _BATCH_ID_RE.match(normalized):
            raise ValueError("batch_id không hợp lệ")
        return normalized


# ----------------------------------------- Nguồn mở rộng (ADMIN05B / TASK 02)
def _normalize_symbol_field(value: str) -> str:
    normalized = str(value).strip().upper()
    if not _SYMBOL_RE.match(normalized):
        raise ValueError("symbol không hợp lệ")
    return normalized


class CompanyProfileItemIn(StrictModel):
    """Hồ sơ doanh nghiệp (nguồn CafeF ``CompanyIntro.ashx``)."""

    symbol: str = Field(min_length=1, max_length=10)
    name: str | None = Field(default=None, max_length=255)
    website: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=20_000)
    logo_url: str | None = Field(default=None, max_length=1000)
    fetched_at: datetime | None = None

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, value: str) -> str:
        return _normalize_symbol_field(value)

    @field_validator("website")
    @classmethod
    def _validate_website(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        raw = str(value).strip()
        if raw.lower().startswith(("http://", "https://")):
            return _validate_public_http_url(raw)[:255]
        if " " in raw or len(raw) > 255:
            raise ValueError("website không hợp lệ")
        return raw

    @field_validator("logo_url")
    @classmethod
    def _validate_logo(cls, value: str | None) -> str | None:
        if value is None or not str(value).strip():
            return None
        return _validate_public_http_url(value)


class CompanyProfileBatchRequest(StrictModel):
    batch_id: str = Field(min_length=6, max_length=64)
    profiles: list[CompanyProfileItemIn] = Field(min_length=1, max_length=2000)

    @field_validator("batch_id")
    @classmethod
    def _validate_batch_id(cls, value: str) -> str:
        normalized = str(value).strip()
        if not _BATCH_ID_RE.match(normalized):
            raise ValueError("batch_id không hợp lệ")
        return normalized


class StockEventItemIn(StrictModel):
    """Lịch sự kiện doanh nghiệp (nguồn CafeF ``LichSuKien.ashx``)."""

    symbol: str = Field(min_length=1, max_length=10)
    event_time: datetime
    event_type: str = Field(min_length=1, max_length=100)
    contents: list[str] = Field(default_factory=list, max_length=20)
    source_time: datetime | None = None

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, value: str) -> str:
        return _normalize_symbol_field(value)

    @field_validator("event_type")
    @classmethod
    def _validate_event_type(cls, value: str) -> str:
        normalized = str(value).strip()
        if not _EVENT_TYPE_RE.match(normalized):
            raise ValueError("event_type không hợp lệ")
        return normalized

    @field_validator("contents")
    @classmethod
    def _clean_contents(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text:
                cleaned.append(text[:1000])
        return cleaned


class StockEventBatchRequest(StrictModel):
    batch_id: str = Field(min_length=6, max_length=64)
    events: list[StockEventItemIn] = Field(min_length=1, max_length=5000)

    @field_validator("batch_id")
    @classmethod
    def _validate_batch_id(cls, value: str) -> str:
        normalized = str(value).strip()
        if not _BATCH_ID_RE.match(normalized):
            raise ValueError("batch_id không hợp lệ")
        return normalized


class FinancialMetricDefinitionIn(StrictModel):
    code: str = Field(min_length=1, max_length=50)
    name: str = Field(min_length=1, max_length=255)
    metric_number: int = Field(default=0, ge=0, le=100_000)


class FinancialIndicatorItemIn(StrictModel):
    """Một kỳ chỉ số tài chính (nguồn CafeF ``FinancialIndicators``)."""

    symbol: str = Field(min_length=1, max_length=10)
    fiscal_year: int = Field(ge=1900, le=2200)
    fiscal_quarter: int = Field(default=0, ge=0, le=4)
    period_type: str | None = Field(default=None, max_length=20)
    data_time: datetime | None = None
    metrics: dict[str, float | None] = Field(default_factory=dict)

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, value: str) -> str:
        return _normalize_symbol_field(value)

    @field_validator("metrics")
    @classmethod
    def _validate_metrics(cls, value: dict[str, float | None]) -> dict[str, float | None]:
        if len(value) > 200:
            raise ValueError("quá nhiều chỉ tiêu trong 1 kỳ")
        cleaned: dict[str, float | None] = {}
        for code, raw in value.items():
            key = str(code or "").strip()
            if not key or len(key) > 50:
                raise ValueError("metric_code không hợp lệ")
            if raw is None:
                cleaned[key] = None
                continue
            number = float(raw)
            if number != number or abs(number) > 1e18:
                raise ValueError("metric_value không hợp lệ")
            cleaned[key] = number
        return cleaned


class FinancialIndicatorBatchRequest(StrictModel):
    batch_id: str = Field(min_length=6, max_length=64)
    definitions: list[FinancialMetricDefinitionIn] = Field(
        default_factory=list, max_length=1000
    )
    items: list[FinancialIndicatorItemIn] = Field(min_length=1, max_length=2000)

    @field_validator("batch_id")
    @classmethod
    def _validate_batch_id(cls, value: str) -> str:
        normalized = str(value).strip()
        if not _BATCH_ID_RE.match(normalized):
            raise ValueError("batch_id không hợp lệ")
        return normalized


__all__ = [
    "AttachmentIn",
    "CompanyProfileBatchRequest",
    "CompanyProfileItemIn",
    "FinancialIndicatorBatchRequest",
    "FinancialIndicatorItemIn",
    "FinancialMetricDefinitionIn",
    "HeartbeatRequest",
    "JobClaimRequest",
    "JobProgressRequest",
    "JobResultRequest",
    "LastJobInfo",
    "NewsBatchRequest",
    "NewsItemIn",
    "PriceBatchRequest",
    "PriceItemIn",
    "QueueInfo",
    "ResourceInfo",
    "StockEventBatchRequest",
    "StockEventItemIn",
    "StrictModel",
]
