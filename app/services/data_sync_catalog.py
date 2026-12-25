"""Danh mục tác vụ đồng bộ + nguồn dữ liệu (ADMIN05B — Data Sync Management).

Đây là **nguồn sự thật duy nhất** cho:
- 17 loại dữ liệu nghiệp vụ mà Admin có thể đồng bộ (kèm trạng thái hỗ trợ
  thực tế dựa trên các script đang tồn tại trong ``app/scripts``).
- Danh sách nhà cung cấp dữ liệu (CafeF, Vnstock/VCI đang hoạt động; các
  nguồn khác đánh dấu ``NOT_IMPLEMENTED`` — không giả định endpoint).
- Kiểu phạm vi (scope) hợp lệ cho từng loại dữ liệu + ràng buộc validate
  thuần Python (dùng chung cho API, worker và test).

Nguyên tắc: **không bịa khả năng**. Loại dữ liệu chưa có bộ đồng bộ thật
được đánh dấu ``supported = False`` kèm lý do; API từ chối tạo job cho chúng.
"""

from __future__ import annotations

import re
from typing import Any

#: Mã chứng khoán hợp lệ (chữ + số, tối đa 10 ký tự).
SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,10}$")

#: Sàn giao dịch được hỗ trợ lọc phạm vi.
EXCHANGES: tuple[str, ...] = ("HOSE", "HNX", "UPCOM")

#: Kiểu phạm vi đồng bộ.
SCOPE_TYPES: tuple[str, ...] = ("symbol", "symbols", "exchange", "all")

#: Giới hạn đầu vào (chống lạm dụng / payload lớn trên VPS 2GB).
MAX_SYMBOLS_PER_JOB = 2000
MIN_DELAY_MS = 0
MAX_DELAY_MS = 10_000
MIN_RETRIES = 0
MAX_RETRIES = 5
MIN_PRIORITY = 1
MAX_PRIORITY = 1000
MIN_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 21_600

#: Trạng thái job (theo spec ADMIN05B.3).
STATUS_PENDING = "PENDING"
STATUS_RUNNING = "RUNNING"
STATUS_SUCCESS = "SUCCESS"
STATUS_PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
STATUS_FAILED = "FAILED"
STATUS_CANCEL_REQUESTED = "CANCEL_REQUESTED"
STATUS_CANCELLED = "CANCELLED"
STATUS_INTERRUPTED = "INTERRUPTED"

JOB_STATUSES: tuple[str, ...] = (
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_SUCCESS,
    STATUS_PARTIAL_SUCCESS,
    STATUS_FAILED,
    STATUS_CANCEL_REQUESTED,
    STATUS_CANCELLED,
    STATUS_INTERRUPTED,
)

#: Job còn "đang hoạt động" (chưa kết thúc) — dùng chống trùng + phục hồi.
ACTIVE_STATUSES: tuple[str, ...] = (
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_CANCEL_REQUESTED,
)

TERMINAL_STATUSES: tuple[str, ...] = (
    STATUS_SUCCESS,
    STATUS_PARTIAL_SUCCESS,
    STATUS_FAILED,
    STATUS_CANCELLED,
    STATUS_INTERRUPTED,
)

#: Trạng thái từng đơn vị (mã/dataset) trong job.
ITEM_PENDING = "PENDING"
ITEM_SUCCESS = "SUCCESS"
ITEM_FAILED = "FAILED"
ITEM_SKIPPED = "SKIPPED"
ITEM_CANCELLED = "CANCELLED"

ITEM_STATUSES: tuple[str, ...] = (
    ITEM_PENDING,
    ITEM_SUCCESS,
    ITEM_FAILED,
    ITEM_SKIPPED,
    ITEM_CANCELLED,
)

#: Loại đơn vị xử lý của từng job type.
GRANULARITY_SYMBOL = "symbol"
GRANULARITY_DATASET = "dataset"
#: Job nội bộ (không gọi nhà cung cấp dữ liệu — chạy nghiệp vụ trong API/worker).
GRANULARITY_JOB = "job"

#: ---- 17 loại dữ liệu nghiệp vụ (ADMIN05B.2) -------------------------------
#: ``supported`` chỉ True khi có bộ đồng bộ thật trong source hiện tại.
JOB_TYPES: dict[str, dict[str, Any]] = {
    "stock_list": {
        "label": "Danh sách mã chứng khoán",
        "supported": True,
        "granularity": GRANULARITY_DATASET,
        "scopes": ("all",),
        "sources": ("vnstock",),
        "description": "Đồng bộ danh mục mã HOSE/HNX/UPCOM từ vnstock (VCI).",
    },
    "prices": {
        "label": "Giá cổ phiếu",
        "supported": True,
        "granularity": GRANULARITY_SYMBOL,
        "scopes": ("symbol", "symbols", "exchange", "all"),
        "sources": ("cafef",),
        "description": "Giá realtime + giá tham chiếu từ CafeF PriceRealTimeHeader.",
    },
    "price_history": {
        "label": "Lịch sử giá",
        "supported": True,
        "granularity": GRANULARITY_SYMBOL,
        "scopes": ("symbol", "symbols", "exchange", "all"),
        "sources": ("vnstock",),
        "description": "Phiên gần nhất vào stock_prices (vnstock Quote.history).",
    },
    "company_profile": {
        "label": "Thông tin doanh nghiệp",
        "supported": True,
        "granularity": GRANULARITY_SYMBOL,
        "scopes": ("symbol", "symbols", "exchange", "all"),
        "sources": ("cafef",),
        "description": "Website, mô tả, logo từ CafeF CompanyIntro.",
    },
    "financial_reports": {
        "label": "Báo cáo tài chính",
        "supported": True,
        "granularity": GRANULARITY_DATASET,
        "scopes": ("all",),
        "sources": ("cafef",),
        "description": "BCTC tổng hợp (GetReportSummary) — chạy toàn bộ theo script hiện có.",
    },
    "financial_indicators": {
        "label": "Chỉ số tài chính",
        "supported": True,
        "granularity": GRANULARITY_DATASET,
        "scopes": ("all",),
        "sources": ("cafef",),
        "description": "Chỉ tiêu quý/năm (FinancialIndicators) — chạy toàn bộ theo script hiện có.",
    },
    "valuation": {
        "label": "Dữ liệu định giá",
        "supported": True,
        "granularity": GRANULARITY_SYMBOL,
        "scopes": ("symbol", "symbols", "exchange", "all"),
        "sources": ("vnstock",),
        "description": "P/E, P/B, P/S, EPS, ROE, ROA (vnstock Fundamental.ratio).",
    },
    "foreign_trading": {
        "label": "Giao dịch khối ngoại",
        "supported": False,
        "granularity": None,
        "scopes": (),
        "sources": (),
        "reason": "Chưa có endpoint công khai được xác minh trong dự án.",
    },
    "events": {
        "label": "Lịch sự kiện",
        "supported": True,
        "granularity": GRANULARITY_DATASET,
        "scopes": ("all",),
        "sources": ("cafef",),
        "description": "Lịch sử sự kiện doanh nghiệp (LichSuKien) — chạy toàn bộ.",
    },
    "management": {
        "label": "Ban lãnh đạo",
        "supported": False,
        "granularity": None,
        "scopes": (),
        "sources": (),
        "reason": "Dự án chưa có script/bảng dữ liệu ban lãnh đạo.",
    },
    "insider_trading": {
        "label": "Giao dịch nội bộ",
        "supported": False,
        "granularity": None,
        "scopes": (),
        "sources": (),
        "reason": "Chưa có nguồn dữ liệu được xác minh trong dự án.",
    },
    "ownership": {
        "label": "Cơ cấu sở hữu",
        "supported": False,
        "granularity": None,
        "scopes": (),
        "sources": (),
        "reason": "Chưa có nguồn dữ liệu được xác minh trong dự án.",
    },
    "news": {
        "label": "Tin tức",
        "supported": True,
        "granularity": GRANULARITY_DATASET,
        "scopes": ("all",),
        "sources": ("cafef",),
        "description": "Tin doanh nghiệp CafeF (News.ashx + bài viết) — chạy toàn bộ.",
    },
    "documents": {
        "label": "Tài liệu doanh nghiệp",
        "supported": False,
        "granularity": None,
        "scopes": (),
        "sources": (),
        "reason": "Tài liệu thu thập kèm tin tức (news_attachments) qua tác vụ Tin tức; chưa có tác vụ tài liệu riêng.",
    },
    "market_data": {
        "label": "Dữ liệu thị trường",
        "supported": False,
        "granularity": None,
        "scopes": (),
        "sources": (),
        "reason": "Chỉ số thị trường đọc trực tiếp từ CafeF khi có yêu cầu (không lưu DB).",
    },
    "top10": {
        "label": "Top 10 cổ phiếu",
        "supported": False,
        "granularity": None,
        "scopes": (),
        "sources": (),
        "reason": "Dữ liệu tính trực tiếp từ bảng giá realtime, không có bảng lưu trữ.",
    },
    "market_map": {
        "label": "Market Map",
        "supported": False,
        "granularity": None,
        "scopes": (),
        "sources": (),
        "reason": "Dữ liệu tính trực tiếp từ bảng giá realtime, không có bảng lưu trữ.",
    },
}

#: ---- Job nội bộ (ADMIN05C) --------------------------------------------------
#: Không phải "loại dữ liệu" theo nghĩa nguồn dữ liệu ⇒ không nằm trong
#: ``JOB_TYPES`` (giữ đúng 17 loại dữ liệu nghiệp vụ) nhưng dùng chung job engine,
#: lịch, lịch sử, hủy, retry. ``internal = True`` ⇒ engine chạy nghiệp vụ nội bộ
#: thay vì gọi data provider.
SYSTEM_JOB_TYPES: dict[str, dict[str, Any]] = {
    "data_quality_check": {
        "label": "Kiểm tra chất lượng dữ liệu",
        "supported": True,
        "granularity": GRANULARITY_JOB,
        "scopes": ("all",),
        "sources": (),
        "internal": True,
        "description": (
            "Quét 11 nhóm kiểm tra chất lượng dữ liệu (chỉ đọc dữ liệu nghiệp vụ, "
            "không tự sửa). Chạy nền để không giữ request của Admin."
        ),
    },
}

#: job_type cho phép tùy chọn ``force_resync`` (ghi đè dữ liệu đã có).
#: Dataset chạy theo script hiện có không hỗ trợ ghi đè hàng loạt ⇒ từ chối 422
#: thay vì âm thầm bỏ qua tùy chọn.
FORCE_RESYNC_SUPPORTED: tuple[str, ...] = (
    "prices",
    "company_profile",
    "price_history",
    "valuation",
)


def job_meta(job_type: str) -> dict[str, Any] | None:
    """Meta của 1 job type (loại dữ liệu nghiệp vụ hoặc job nội bộ)."""
    return JOB_TYPES.get(job_type) or SYSTEM_JOB_TYPES.get(job_type)


def is_system_job(job_type: str) -> bool:
    return bool(SYSTEM_JOB_TYPES.get(job_type, {}).get("internal"))


def supports_force_resync(job_type: str) -> bool:
    return job_type in FORCE_RESYNC_SUPPORTED


#: ---- Nhà cung cấp dữ liệu ---------------------------------------------------
#: Chỉ nguồn có ``implemented=True`` mới được chạy job thật. Các nguồn khác
#: được đánh dấu NOT_IMPLEMENTED và không khai báo capability nào.
PROVIDER_DEFINITIONS: dict[str, dict[str, Any]] = {
    "cafef": {
        "name": "CafeF",
        "implemented": True,
        "status": "ACTIVE",
        "priority": 10,
        "rate_limit_per_minute": 120,
        "timeout_seconds": 15,
        "retry_count": 2,
        "delay_ms": 200,
        "capabilities": (
            "prices",
            "company_profile",
            "events",
            "financial_indicators",
            "financial_reports",
            "news",
        ),
        "notes": "Nguồn công khai CafeF đang dùng trong các script hiện có.",
    },
    "vnstock": {
        "name": "Vnstock (VCI)",
        "implemented": True,
        "status": "ACTIVE",
        "priority": 20,
        "rate_limit_per_minute": 30,
        "timeout_seconds": 30,
        "retry_count": 1,
        "delay_ms": 500,
        "capabilities": ("stock_list", "price_history", "valuation"),
        "notes": "Thư viện vnstock nguồn VCI — chạy trên VPS chính (không chuyển collector 512MB).",
    },
    "vietstock": {
        "name": "Vietstock",
        "implemented": False,
        "status": "NOT_IMPLEMENTED",
        "priority": 30,
        "rate_limit_per_minute": 60,
        "timeout_seconds": 15,
        "retry_count": 2,
        "delay_ms": 200,
        "capabilities": (),
        "notes": "Chưa xác minh endpoint + quyền truy cập.",
    },
    "vndirect": {
        "name": "VNDIRECT",
        "implemented": False,
        "status": "NOT_IMPLEMENTED",
        "priority": 40,
        "rate_limit_per_minute": 60,
        "timeout_seconds": 15,
        "retry_count": 2,
        "delay_ms": 200,
        "capabilities": (),
        "notes": "Chưa xác minh endpoint + quyền truy cập.",
    },
    "ssi": {
        "name": "SSI",
        "implemented": False,
        "status": "NOT_IMPLEMENTED",
        "priority": 50,
        "rate_limit_per_minute": 60,
        "timeout_seconds": 15,
        "retry_count": 2,
        "delay_ms": 200,
        "capabilities": (),
        "notes": "Chưa xác minh endpoint + quyền truy cập.",
    },
    "tcbs": {
        "name": "TCBS",
        "implemented": False,
        "status": "NOT_IMPLEMENTED",
        "priority": 60,
        "rate_limit_per_minute": 60,
        "timeout_seconds": 15,
        "retry_count": 2,
        "delay_ms": 200,
        "capabilities": (),
        "notes": "Chưa xác minh endpoint + quyền truy cập.",
    },
    "hose": {
        "name": "HOSE (nguồn chính thức)",
        "implemented": False,
        "status": "NOT_IMPLEMENTED",
        "priority": 70,
        "rate_limit_per_minute": 30,
        "timeout_seconds": 20,
        "retry_count": 1,
        "delay_ms": 500,
        "capabilities": (),
        "notes": "Chưa xác minh endpoint + quyền truy cập.",
    },
    "hnx": {
        "name": "HNX (nguồn chính thức)",
        "implemented": False,
        "status": "NOT_IMPLEMENTED",
        "priority": 80,
        "rate_limit_per_minute": 30,
        "timeout_seconds": 20,
        "retry_count": 1,
        "delay_ms": 500,
        "capabilities": (),
        "notes": "Chưa xác minh endpoint + quyền truy cập.",
    },
}

def job_type_label(job_type: str) -> str:
    return str((job_meta(job_type) or {}).get("label") or job_type)


def is_supported_job_type(job_type: str) -> bool:
    return bool((job_meta(job_type) or {}).get("supported"))


def supported_job_types() -> tuple[str, ...]:
    return tuple(code for code, meta in JOB_TYPES.items() if meta.get("supported"))


def is_implemented_provider(code: str) -> bool:
    return bool(PROVIDER_DEFINITIONS.get(code, {}).get("implemented"))


def provider_supports(code: str, job_type: str) -> bool:
    meta = PROVIDER_DEFINITIONS.get(code) or {}
    if not meta.get("implemented"):
        return False
    return job_type in (meta.get("capabilities") or ())


def default_source_for(job_type: str) -> str | None:
    """Nguồn mặc định (ưu tiên thấp nhất) cho 1 loại dữ liệu."""
    candidates = [
        code
        for code in (JOB_TYPES.get(job_type, {}).get("sources") or ())
        if provider_supports(code, job_type)
    ]
    if not candidates:
        return None
    return sorted(
        candidates,
        key=lambda c: (int(PROVIDER_DEFINITIONS[c].get("priority") or 100), c),
    )[0]


def normalize_symbol(raw: Any) -> str | None:
    """Chuẩn hoá 1 mã: in hoa, bỏ khoảng trắng; ``None`` nếu không hợp lệ."""
    if raw is None:
        return None
    symbol = str(raw).strip().upper()
    if not symbol or not SYMBOL_RE.match(symbol):
        return None
    return symbol


def normalize_symbols(values: Any) -> tuple[list[str], list[str]]:
    """Trả ``(hợp_lệ, không_hợp_lệ)`` — giữ thứ tự, loại trùng."""
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    if not isinstance(values, (list, tuple, set)):
        return valid, invalid
    for raw in values:
        normalized = normalize_symbol(raw)
        if normalized is None:
            invalid.append(str(raw)[:20])
            continue
        if normalized in seen:
            continue
        seen.add(normalized)
        valid.append(normalized)
    return valid, invalid


def validate_scope(
    job_type: str,
    scope_type: str,
    *,
    symbols: list[str] | None,
    exchange: str | None,
) -> tuple[str, str, list[str]]:
    """Validate phạm vi đồng bộ theo loại dữ liệu.

    Trả về ``(scope_type, scope_value, normalized_symbols)``.
    Ném ``ValueError`` với thông báo tiếng Việt khi không hợp lệ.
    """
    meta = job_meta(job_type)
    if not meta:
        raise ValueError("Loại dữ liệu đồng bộ không hợp lệ.")
    if not meta.get("supported"):
        raise ValueError(
            f"Loại dữ liệu “{meta.get('label', job_type)}” chưa có bộ đồng bộ thật. "
            f"{meta.get('reason', '')}".strip()
        )
    allowed = tuple(meta.get("scopes") or ())
    if scope_type not in SCOPE_TYPES:
        raise ValueError("Phạm vi đồng bộ không hợp lệ.")
    if scope_type not in allowed:
        labels = ", ".join(allowed) or "—"
        raise ValueError(
            f"Loại dữ liệu “{meta.get('label')}” chỉ hỗ trợ phạm vi: {labels}."
        )

    if scope_type == "symbol":
        valid, invalid = normalize_symbols(symbols or [])
        if invalid:
            raise ValueError("Mã chứng khoán không hợp lệ: " + ", ".join(invalid[:5]))
        if len(valid) != 1:
            raise ValueError("Phạm vi “một mã” yêu cầu đúng 1 mã chứng khoán.")
        return scope_type, valid[0], valid

    if scope_type == "symbols":
        valid, invalid = normalize_symbols(symbols or [])
        if invalid:
            raise ValueError("Mã chứng khoán không hợp lệ: " + ", ".join(invalid[:5]))
        if not valid:
            raise ValueError("Danh sách mã chứng khoán không được để trống.")
        if len(valid) > MAX_SYMBOLS_PER_JOB:
            raise ValueError(f"Tối đa {MAX_SYMBOLS_PER_JOB} mã cho một tác vụ.")
        return scope_type, ",".join(valid), valid

    if scope_type == "exchange":
        code = str(exchange or "").strip().upper()
        if code not in EXCHANGES:
            raise ValueError("Sàn giao dịch phải là HOSE, HNX hoặc UPCOM.")
        return scope_type, code, []

    return "all", "ALL", []

