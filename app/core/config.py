"""Cấu hình tập trung cho StockMate API.

Mọi biến môi trường được đọc tại **một chỗ duy nhất**. Không module nào khác
được gọi ``os.getenv`` trực tiếp để tránh cấu hình phân tán.

Nguyên tắc:
- Không có default cho ``JWT_SECRET_KEY`` (bắt buộc phải cấu hình, tối thiểu 32 ký tự).
- Không có default password database.
- Không log/không in giá trị secret.
- Tách hành vi theo ``APP_ENV``: ``development`` / ``testing`` / ``production``.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnv = Literal["development", "testing", "production"]

# Thư mục gốc repository StockMateApi (…/StockMateApi)
BASE_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = BASE_DIR / ".env"

#: Giá trị secret hay gặp trong template / tutorial — phải bị từ chối.
_WEAK_SECRET_VALUES = {
    "changeme",
    "change-me",
    "secret",
    "secretkey",
    "your-secret-key",
    "your_secret_key",
    "supersecret",
    "password",
    "jwt-secret",
    "jwt_secret",
    "todo",
    "example",
}

#: Hostname được phép cho proxy PDF (giữ tương thích Mobile App hiện tại).
#: Danh sách này chỉ gồm host nguồn tài liệu CafeF đang dùng trong source.
DEFAULT_PDF_PROXY_ALLOWED_HOSTS = (
    "cafef.vn",
    "www.cafef.vn",
    "m.cafef.vn",
    "cafefnew.mediacdn.vn",
    "cafef1.mediacdn.vn",
)

#: Origin CORS mặc định cho từng môi trường.
#: Phase 06 (WEB00): bổ sung domain chính thức của Website StockMate 2.0
#: (stockmate.io.vn). Giữ nguyên các origin cũ (duyverse.com) vì chưa xác nhận
#: có ứng dụng nào ngừng sử dụng; KHÔNG dùng wildcard cho request có credentials.
_DEV_CORS_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "https://duyverse.com",
    "https://www.duyverse.com",
    "https://stockmate.io.vn",
    "https://www.stockmate.io.vn",
)
_PROD_CORS_ORIGINS = (
    "https://duyverse.com",
    "https://www.duyverse.com",
    "https://stockmate.io.vn",
    "https://www.stockmate.io.vn",
)


def _split_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


class Settings(BaseSettings):
    """Cấu hình ứng dụng (đọc từ biến môi trường / file .env)."""

    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---------------------------------------------------------------- Ứng dụng
    APP_ENV: AppEnv = "development"
    #: None ⇒ suy ra từ APP_ENV (development/testing: True, production: False)
    DEBUG: bool | None = None
    #: None ⇒ True ở development/testing, False ở production
    ENABLE_DOCS: bool | None = None
    #: Log dạng JSON (phù hợp thu thập log tập trung). Mặc định text.
    LOG_JSON: bool = False
    #: Mức log: DEBUG/INFO/WARNING/ERROR.
    LOG_LEVEL: str = "INFO"

    # --------------------------------------------------------------- Database
    DB_HOST: str = "127.0.0.1"
    DB_PORT: int = Field(default=3306, ge=1, le=65535)
    DB_NAME: str = "stockmate"
    DB_USER: str = "stockmate_user"
    #: Không có default — để trống nếu database dùng unix socket/trust local.
    DB_PASSWORD: str = ""
    #: Nếu được set, ưu tiên hơn các DB_* ở trên (tương thích ngược).
    DATABASE_URL: str | None = None

    DB_POOL_SIZE: int = Field(default=2, ge=1, le=50)
    DB_MAX_OVERFLOW: int = Field(default=0, ge=0, le=50)
    DB_POOL_RECYCLE: int = Field(default=1800, ge=0)
    DB_CONNECT_TIMEOUT: int = Field(default=10, ge=1, le=120)

    # -------------------------------------------------------------------- JWT
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    #: Thời hạn token **kiểu cũ** (1 JWT dài hạn). Giữ nguyên để không phá hợp đồng cũ.
    JWT_EXPIRE_MINUTES: int = Field(default=1440, ge=1)

    # --------------------------------------------------- Token & session (02B)
    #: Access token ngắn hạn (mặc định 30 phút) — cấu hình được.
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=30, ge=1, le=1440)
    #: Refresh token tối đa 30 ngày.
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=30, ge=1, le=90)
    #: Chấp nhận JWT kiểu cũ (không có ``sid``) trong giai đoạn chuyển tiếp.
    #: Đặt ``false`` sau khi toàn bộ người dùng đã nâng cấp app.
    ALLOW_LEGACY_TOKENS: bool = True
    #: Mốc thời gian (ISO 8601, UTC) để vô hiệu hoá TOÀN BỘ token kiểu cũ (không ``sid``)
    #: phát hành TRƯỚC mốc này — cơ chế chuyển tiếp an toàn mà không cần đổi secret.
    #: Ví dụ: ``LEGACY_TOKEN_CUTOFF=2026-12-20T00:00:00Z``. Để trống ⇒ không áp dụng.
    LEGACY_TOKEN_CUTOFF: str = ""
    #: Gia hạn trượt (sliding) khi refresh: mỗi lần rotate cấp lại hạn mới.
    #: Mặc định ``false`` để giữ nguyên hành vi Phase 02B (hạn tuyệt đối 30 ngày).
    REFRESH_TOKEN_SLIDING_ENABLED: bool = False
    #: Trần tuyệt đối (ngày) của một phiên khi bật sliding (kể từ lúc tạo phiên).
    REFRESH_TOKEN_ABSOLUTE_MAX_DAYS: int = Field(default=90, ge=1, le=365)
    #: Số hash token đã rotate được lưu mỗi phiên để phát hiện reuse nhiều vòng.
    REFRESH_TOKEN_HISTORY_MAX: int = Field(default=10, ge=1, le=50)
    #: Số ngày giữ bản ghi lịch sử token (dọn dẹp định kỳ).
    REFRESH_TOKEN_HISTORY_RETENTION_DAYS: int = Field(default=30, ge=1, le=365)
    #: Cửa sổ (giây) bỏ qua thu hồi khi client gửi trùng refresh token do retry mạng.
    #: Mặc định ``0`` = TẮT (thu hồi ngay khi phát hiện reuse — hành vi 02B).
    REFRESH_REUSE_GRACE_SECONDS: int = Field(default=0, ge=0, le=120)

    # ------------------------------------------------------------ Rate limiting
    AUTH_RATE_LIMIT_ENABLED: bool = True
    #: Số lần đăng nhập sai tối đa / định danh (IP) trong 1 cửa sổ.
    AUTH_LOGIN_MAX_FAILURES: int = Field(default=5, ge=1, le=100)
    #: Cửa sổ đếm login thất bại (giây).
    AUTH_LOGIN_WINDOW_SECONDS: int = Field(default=60, ge=1, le=3600)
    #: Số request tối đa / phút cho register, refresh, đổi mật khẩu, xoá tài khoản.
    AUTH_SENSITIVE_MAX_PER_MINUTE: int = Field(default=10, ge=1, le=600)
    #: Số request PDF proxy tối đa / phút / IP.
    PDF_PROXY_RATE_LIMIT_PER_MINUTE: int = Field(default=30, ge=1, le=600)
    #: Số kết nối PDF proxy đồng thời tối đa (phù hợp VPS 1 CPU / 2 GB).
    PDF_PROXY_MAX_CONCURRENT: int = Field(default=2, ge=1, le=20)
    #: Giới hạn số khoá limiter lưu trong bộ nhớ (chống phình RAM).
    RATE_LIMIT_MAX_KEYS: int = Field(default=20000, ge=100, le=200000)
    #: Thời gian sống tối đa của 1 khoá limiter rảnh (giây).
    RATE_LIMIT_KEY_TTL_SECONDS: int = Field(default=900, ge=60, le=86400)
    #: Chỉ tin header ``X-Forwarded-For`` khi API nằm sau reverse proxy tin cậy.
    #: Mặc định ``False`` để client không thể giả IP.
    TRUST_PROXY_HEADERS: bool = False
    #: Danh sách IP proxy tin cậy (cách nhau bởi dấu phẩy). Rỗng ⇒ chỉ tin loopback
    #: (``127.0.0.1``/``::1`` — trường hợp Nginx chạy cùng máy).
    TRUSTED_PROXY_IPS: str = ""

    # ------------------------------------------------------------------- CORS
    #: Danh sách origin cách nhau bởi dấu phẩy. Để trống ⇒ dùng default theo APP_ENV.
    CORS_ORIGINS: str = ""

    # ------------------------------------------------------------- HTTP client
    #: Timeout mặc định cho các lời gọi HTTP ra ngoài (giây).
    HTTP_TIMEOUT: float = Field(default=15.0, gt=0, le=120)
    #: Số lần thử lại tối đa cho HTTP nguồn dữ liệu (retry có backoff + jitter).
    HTTP_MAX_RETRIES: int = Field(default=3, ge=0, le=10)
    #: Backoff cơ sở (giây) và trần backoff.
    HTTP_RETRY_BACKOFF: float = Field(default=0.5, gt=0, le=30)
    HTTP_RETRY_BACKOFF_MAX: float = Field(default=8.0, gt=0, le=120)
    #: Thời gian chờ tối đa khi nguồn trả 429 mà không có Retry-After (giây).
    HTTP_RETRY_AFTER_MAX: float = Field(default=30.0, ge=0, le=300)
    #: Giới hạn kích thước JSON nguồn (byte) để tránh payload bất thường.
    HTTP_MAX_JSON_BYTES: int = Field(default=5 * 1024 * 1024, ge=1024)

    # --------------------------------------------------- In-process TTL cache
    #: Tắt cache để debug/so sánh benchmark (mặc định bật).
    CACHE_ENABLED: bool = True
    #: Giới hạn tài nguyên cache trong mỗi process.
    CACHE_MAX_ENTRIES: int = Field(default=512, ge=1, le=10000)
    CACHE_MAX_BYTES: int = Field(default=8 * 1024 * 1024, ge=64 * 1024)
    #: TTL (giây) theo nhóm dữ liệu — điều chỉnh theo tần suất đồng bộ thực tế.
    CACHE_TTL_REALTIME: int = Field(default=8, ge=1, le=300)
    CACHE_TTL_MARKET: int = Field(default=10, ge=1, le=300)
    CACHE_TTL_TOP10: int = Field(default=20, ge=1, le=600)
    CACHE_TTL_MARKET_MAP: int = Field(default=20, ge=1, le=600)
    CACHE_TTL_STOCK_LIST: int = Field(default=30, ge=1, le=3600)
    CACHE_TTL_STOCK_PROFILE: int = Field(default=300, ge=1, le=86400)
    CACHE_TTL_PRICE_HISTORY: int = Field(default=120, ge=1, le=86400)
    CACHE_TTL_FINANCIAL: int = Field(default=900, ge=1, le=86400)
    CACHE_TTL_NEWS: int = Field(default=600, ge=1, le=86400)
    CACHE_TTL_NEWS_CATEGORIES: int = Field(default=900, ge=1, le=86400)
    #: Thời gian giữ stale để cứu khi nguồn công khai lỗi (0 = không dùng).
    CACHE_STALE_FINANCIAL: int = Field(default=3600, ge=0, le=86400)

    # ----------------------------------------------------- Price alerts / jobs
    #: Giá trong `stocks` cũ hơn số phút này bị coi là stale ⇒ không gửi alert.
    PRICE_ALERT_MAX_PRICE_AGE_MINUTES: int = Field(default=60, ge=0, le=43200)
    #: Số ngày giữ log push tin tức trước khi dọn (0 = không dọn).
    NEWS_PUSH_LOG_RETENTION_DAYS: int = Field(default=180, ge=0, le=3650)
    #: Số user tối đa xử lý mỗi lượt chạy news notification (batch).
    NEWS_NOTIFICATION_MAX_USERS: int = Field(default=2000, ge=1, le=100000)
    #: Chỉ gửi tin mới hơn số giờ này (tránh gửi lại tin cũ sau restart).
    NEWS_NOTIFICATION_MAX_AGE_HOURS: int = Field(default=48, ge=1, le=720)

    # ------------------------------------- Push delivery (Phase 02E / Task 05-06)
    #: Số lần thử gửi tối đa cho một thông báo (không gửi lại vô hạn).
    PUSH_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=10)
    #: Thời gian lease khi một tiến trình đang gửi (processing). Quá hạn ⇒ coi như
    #: tiến trình bị kill và cho phép phục hồi (tránh mất thông báo).
    PUSH_PROCESSING_LEASE_MINUTES: int = Field(default=5, ge=1, le=120)
    #: Backoff cơ sở giữa các lần retry (phút). Retry lần n ⇒ backoff × n.
    PUSH_RETRY_BACKOFF_MINUTES: int = Field(default=10, ge=1, le=1440)
    #: Số ngày giữ ticket/receipt id trước khi dọn khỏi bảng notifications.
    PUSH_RECEIPT_RETENTION_DAYS: int = Field(default=14, ge=0, le=180)
    #: Số ticket tối đa gửi trong 1 request kiểm tra receipt (Expo giới hạn 1000).
    PUSH_RECEIPT_BATCH_SIZE: int = Field(default=300, ge=1, le=1000)
    #: Ngày lễ không giao dịch (CSV, ``YYYY-MM-DD``). Rỗng ⇒ chỉ dựa vào cuối tuần.
    MARKET_HOLIDAYS: str = ""
    #: Các thứ đóng cửa (0=Thứ 2 … 6=Chủ nhật), CSV. Mặc định 5,6 (T7, CN).
    MARKET_CLOSED_WEEKDAYS: str = "5,6"
    #: Thư mục chứa lock file của cron jobs (mặc định phù hợp VPS/Linux).
    JOB_LOCK_DIR: str = "/tmp/stockmate-locks"
    #: Timeout tổng thể mặc định cho 1 job (giây).
    JOB_TIMEOUT_SECONDS: int = Field(default=1800, ge=30, le=21600)

    # ---------------------------------------------------------- Proxy PDF (SSRF)
    #: Allowlist hostname chính xác, cách nhau bởi dấu phẩy.
    PDF_PROXY_ALLOWED_HOSTS: str = ",".join(DEFAULT_PDF_PROXY_ALLOWED_HOSTS)
    #: Giới hạn kích thước file tải về (byte). Mặc định 20 MB.
    PDF_PROXY_MAX_BYTES: int = Field(default=20 * 1024 * 1024, ge=1024)
    PDF_PROXY_TIMEOUT: float = Field(default=15.0, gt=0, le=120)
    #: Thời gian tải TỔNG THỂ tối đa (giây) — chặn file kéo dài bất thường.
    PDF_PROXY_TOTAL_TIMEOUT: float = Field(default=30.0, gt=0, le=300)
    #: Số lần theo redirect tối đa (0 = không follow — an toàn nhất).
    PDF_PROXY_MAX_REDIRECTS: int = Field(default=0, ge=0, le=3)

    # ------------------------------------------------- Stored procedure endpoint
    #: Mặc định TẮT. Bật có kiểm soát bằng env khi thật sự cần.
    STORE_ENDPOINT_ENABLED: bool = False
    #: Allowlist bổ sung (tên procedure, cách nhau bởi dấu phẩy) — vẫn phải là admin.
    STORE_PROCEDURE_ALLOWLIST: str = ""

    # -------------------------------------------------------------- Validators
    @field_validator("JWT_SECRET_KEY")
    @classmethod
    def _validate_jwt_secret(cls, value: str) -> str:
        secret = (value or "").strip()
        if not secret:
            raise ValueError(
                "JWT_SECRET_KEY chưa được cấu hình. "
                "Đặt biến môi trường JWT_SECRET_KEY (>= 32 ký tự) trước khi chạy API."
            )
        if secret.lower() in _WEAK_SECRET_VALUES:
            raise ValueError(
                "JWT_SECRET_KEY đang dùng giá trị mặc định/placeholder không an toàn."
            )
        if len(secret) < 32:
            raise ValueError("JWT_SECRET_KEY phải dài tối thiểu 32 ký tự.")
        return secret

    @field_validator("JWT_ALGORITHM")
    @classmethod
    def _validate_algorithm(cls, value: str) -> str:
        algorithm = (value or "").strip().upper()
        allowed = {"HS256", "HS384", "HS512"}
        if algorithm not in allowed:
            raise ValueError(f"JWT_ALGORITHM không được hỗ trợ: {value!r}.")
        return algorithm

    @field_validator("APP_ENV", mode="before")
    @classmethod
    def _normalize_app_env(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip().lower()
            aliases = {"dev": "development", "test": "testing", "prod": "production"}
            return aliases.get(normalized, normalized)
        return value

    @model_validator(mode="after")
    def _apply_env_defaults(self) -> "Settings":
        if self.DEBUG is None:
            self.DEBUG = self.APP_ENV != "production"
        if self.ENABLE_DOCS is None:
            self.ENABLE_DOCS = self.APP_ENV != "production"
        if self.APP_ENV == "production" and self.DEBUG:
            # Không cho phép DEBUG=true ở production (tránh lộ stack trace).
            self.DEBUG = False
        return self

    # -------------------------------------------------------------- Properties
    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    @property
    def cors_origins(self) -> list[str]:
        """Danh sách origin CORS đã chuẩn hoá theo môi trường."""
        configured = _split_csv(self.CORS_ORIGINS)
        if configured:
            origins = configured
        elif self.APP_ENV == "production":
            origins = list(_PROD_CORS_ORIGINS)
        else:
            origins = list(_DEV_CORS_ORIGINS)
        # Loại trùng nhưng giữ thứ tự.
        return list(dict.fromkeys(origins))

    @property
    def pdf_proxy_allowed_hosts(self) -> tuple[str, ...]:
        hosts = [host.lower() for host in _split_csv(self.PDF_PROXY_ALLOWED_HOSTS)]
        return tuple(dict.fromkeys(hosts))

    @property
    def store_procedure_allowlist(self) -> tuple[str, ...]:
        return tuple(_split_csv(self.STORE_PROCEDURE_ALLOWLIST))

    @property
    def trusted_proxy_ips(self) -> tuple[str, ...]:
        """IP proxy tin cậy. Rỗng ⇒ chỉ loopback (an toàn cho Nginx same-host)."""
        configured = tuple(ip.lower() for ip in _split_csv(self.TRUSTED_PROXY_IPS))
        return configured or ("127.0.0.1", "::1")

    @property
    def legacy_token_cutoff(self):
        """Mốc ``LEGACY_TOKEN_CUTOFF`` dạng datetime UTC (naive) hoặc ``None``."""
        raw = (self.LEGACY_TOKEN_CUTOFF or "").strip()
        if not raw:
            return None
        from datetime import datetime, timezone

        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed

    @property
    def sqlalchemy_url(self) -> str:
        """URL kết nối SQLAlchemy (password được URL-encode)."""
        if self.DATABASE_URL:
            return self.DATABASE_URL

        credentials = quote_plus(self.DB_USER)
        if self.DB_PASSWORD:
            credentials = f"{credentials}:{quote_plus(self.DB_PASSWORD)}"
        return (
            f"mysql+pymysql://{credentials}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
            "?charset=utf8mb4"
        )

    def safe_summary(self) -> dict[str, object]:
        """Tóm tắt cấu hình **không chứa secret** (dùng cho log/report)."""
        return {
            "APP_ENV": self.APP_ENV,
            "DEBUG": self.DEBUG,
            "ENABLE_DOCS": self.ENABLE_DOCS,
            "DB_HOST": self.DB_HOST,
            "DB_PORT": self.DB_PORT,
            "DB_NAME": self.DB_NAME,
            "DB_PASSWORD_SET": bool(self.DB_PASSWORD),
            "JWT_SECRET_KEY_SET": bool(self.JWT_SECRET_KEY),
            "JWT_ALGORITHM": self.JWT_ALGORITHM,
            "JWT_EXPIRE_MINUTES": self.JWT_EXPIRE_MINUTES,
            "ACCESS_TOKEN_EXPIRE_MINUTES": self.ACCESS_TOKEN_EXPIRE_MINUTES,
            "REFRESH_TOKEN_EXPIRE_DAYS": self.REFRESH_TOKEN_EXPIRE_DAYS,
            "ALLOW_LEGACY_TOKENS": self.ALLOW_LEGACY_TOKENS,
            "LEGACY_TOKEN_CUTOFF_SET": bool(self.legacy_token_cutoff),
            "REFRESH_TOKEN_SLIDING_ENABLED": self.REFRESH_TOKEN_SLIDING_ENABLED,
            "REFRESH_TOKEN_ABSOLUTE_MAX_DAYS": self.REFRESH_TOKEN_ABSOLUTE_MAX_DAYS,
            "REFRESH_TOKEN_HISTORY_MAX": self.REFRESH_TOKEN_HISTORY_MAX,
            "TRUST_PROXY_HEADERS": self.TRUST_PROXY_HEADERS,
            "TRUSTED_PROXY_IPS": list(self.trusted_proxy_ips),
            "AUTH_RATE_LIMIT_ENABLED": self.AUTH_RATE_LIMIT_ENABLED,
            "AUTH_LOGIN_MAX_FAILURES": self.AUTH_LOGIN_MAX_FAILURES,
            "AUTH_LOGIN_WINDOW_SECONDS": self.AUTH_LOGIN_WINDOW_SECONDS,
            "PDF_PROXY_RATE_LIMIT_PER_MINUTE": self.PDF_PROXY_RATE_LIMIT_PER_MINUTE,
            "PDF_PROXY_MAX_CONCURRENT": self.PDF_PROXY_MAX_CONCURRENT,
            "CORS_ORIGINS": self.cors_origins,
            "HTTP_TIMEOUT": self.HTTP_TIMEOUT,
            "PDF_PROXY_ALLOWED_HOSTS": list(self.pdf_proxy_allowed_hosts),
            "PDF_PROXY_MAX_BYTES": self.PDF_PROXY_MAX_BYTES,
            "PDF_PROXY_TIMEOUT": self.PDF_PROXY_TIMEOUT,
            "PDF_PROXY_MAX_REDIRECTS": self.PDF_PROXY_MAX_REDIRECTS,
            "STORE_ENDPOINT_ENABLED": self.STORE_ENDPOINT_ENABLED,
            "STORE_PROCEDURE_ALLOWLIST": list(self.store_procedure_allowlist),
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Trả về instance Settings (cache 1 lần cho mỗi process)."""
    return Settings()


__all__ = [
    "BASE_DIR",
    "DEFAULT_PDF_PROXY_ALLOWED_HOSTS",
    "ENV_FILE",
    "Settings",
    "get_settings",
]
