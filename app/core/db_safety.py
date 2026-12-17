"""Database Safety Gate (Phase 05 / Task 00).

Mục tiêu: **không bao giờ** để tiến trình local/test kết nối nhầm database
remote/production (sự cố Phase 04: backend đọc `.env` production và kết nối
``157.66.100.69/stockmate`` bằng user ``root``).

Nguyên tắc:
1. ``APP_ENV`` lạ ⇒ **raise**, không fallback về production/development.
2. Development/Testing chỉ được dùng host loopback (hoặc host trong allowlist
   container nội bộ tường minh) và database/user thuộc miền test/dev.
3. Production chỉ chạy khi có cờ ``STOCKMATE_ALLOW_PRODUCTION_DB=1``; chặn
   user ``root``/admin và yêu cầu đúng tên DB production.
4. Nếu có ``DATABASE_URL`` thì phải **khớp** với ``DB_*`` sau khi parse; URL
   remote nhưng DB_HOST localhost cũng bị chặn.
5. **R01.1**: ``create_safe_engine`` kiểm tra **chính URL cuối cùng** truyền
   cho ``create_engine`` (driver/host/port/database/user/password/query) —
   không chỉ tin ``settings.DB_*``. URL khác cấu hình đã xác minh ⇒ từ chối,
   engine factory không được gọi.
6. Host được phân loại bằng ``ipaddress`` (IPv4 + IPv6), allowlist container
   phải tường minh và bản thân allowlist cũng không được chứa host Internet.
7. Guard chạy **trước** khi tạo engine/connection.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, unquote, urlsplit

APP_ENVS = ("development", "testing", "production")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
PRODUCTION_DB_NAME = "stockmate"
TEST_DB_PREFIX = "stockmate_test"
DEV_DB_PREFIXES = ("stockmate_test", "stockmate_dev")
FORBIDDEN_USERS = frozenset({"root", "admin", "mysql", "superuser", "sa"})
ALLOW_PRODUCTION_ENV = "STOCKMATE_ALLOW_PRODUCTION_DB"
ALLOW_HOSTS_ENV = "STOCKMATE_ALLOW_DB_HOSTS"

#: Chỉ chấp nhận driver MySQL/MariaDB dùng PyMySQL (engine hiện tại).
ALLOWED_DRIVERS = frozenset(
    {"mysql", "mysql+pymysql", "mysql+mysqldb", "mariadb", "mariadb+pymysql"}
)

#: Query parameter được phép trên URL kết nối (không đổi đích kết nối).
SAFE_QUERY_PARAMS = frozenset(
    {
        "charset",
        "collation",
        "use_unicode",
        "connect_timeout",
        "read_timeout",
        "write_timeout",
        "ssl_ca",
        "ssl_cert",
        "ssl_key",
        "ssl_verify_cert",
        "ssl_verify_identity",
        "ssl_check_hostname",
    }
)

#: Các loại host trả về từ ``classify_host``.
HOST_KINDS = (
    "loopback",
    "private-ip",  # RFC1918 / IPv6 ULA — chỉ dùng khi allowlist tường minh
    "container-name",  # tên service Docker không có dấu chấm
    "public-ip",
    "hostname",  # DNS có dấu chấm — không tin tưởng ngoài production
    "unspecified",
    "link-local",
    "multicast",
    "reserved",
    "empty",
)


class UnsafeDatabaseConfig(RuntimeError):
    """Cấu hình database không an toàn — dừng trước khi tạo kết nối."""


def normalize_app_env(value: object) -> str:
    """Chuẩn hoá APP_ENV; giá trị lạ ⇒ raise (không fallback)."""
    raw = str(value or "").strip().lower()
    aliases = {"dev": "development", "test": "testing", "prod": "production"}
    env = aliases.get(raw, raw)
    if env not in APP_ENVS:
        raise UnsafeDatabaseConfig(
            f"APP_ENV={value!r} không hợp lệ. Chỉ nhận: {', '.join(APP_ENVS)}."
        )
    return env


def _strip_brackets(host: str) -> str:
    value = str(host or "").strip()
    if value.startswith("[") and value.endswith("]"):
        return value[1:-1]
    return value


def classify_host(host: str) -> str:
    """Phân loại host bằng ``ipaddress`` (IPv4/IPv6) — không đoán theo chuỗi."""
    value = _strip_brackets(host).strip().lower()
    if not value:
        return "empty"
    if value == "localhost":
        return "loopback"

    # IPv6 zone id (fe80::1%eth0) ⇒ bỏ phần zone để parse, vẫn bị chặn sau đó.
    candidate = value.split("%", 1)[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        address = None

    if address is not None:
        mapped = getattr(address, "ipv4_mapped", None)
        if mapped is not None:
            address = mapped
        if address.is_loopback:
            return "loopback"
        if address.is_unspecified:
            return "unspecified"
        if address.is_link_local:
            return "link-local"
        if address.is_multicast:
            return "multicast"
        if address.is_private:
            return "private-ip"
        if address.is_reserved:
            return "reserved"
        return "public-ip"

    # Hostname: tên container (không dấu chấm) vs DNS (có dấu chấm).
    if ":" in value or "." in value:
        return "hostname"
    if all(char.isalnum() or char in {"-", "_"} for char in value):
        return "container-name"
    return "hostname"


def is_loopback_host(host: str) -> bool:
    return classify_host(host) == "loopback"


def is_remote_host(host: str) -> bool:
    """True nếu host trỏ ra ngoài phạm vi local/test an toàn."""
    kind = classify_host(host)
    return kind in {
        "empty",
        "public-ip",
        "hostname",
        "unspecified",
        "link-local",
        "multicast",
        "reserved",
    }


@dataclass(frozen=True)
class DatabaseConfigSummary:
    app_env: str
    host: str
    port: int
    database: str
    user: str
    url_source: str
    driver: str = "mysql+pymysql"

    def safe_dict(self) -> dict[str, Any]:
        """Tóm tắt không chứa password."""
        return {
            "app_env": self.app_env,
            "host": self.host,
            "port": self.port,
            "database": self.database,
            "user": self.user,
            "url_source": self.url_source,
            "driver": self.driver,
        }
def parse_database_url(url: str) -> dict[str, Any]:
    """Parse ``mysql+pymysql://user:pass@host:port/db?charset=...``.

    R01.1: kiểm tra **driver** và **query parameters** (chúng có thể thay đổi
    cách kết nối: ``unix_socket``, ``host``, ``init_command``...).
    """
    raw = str(url or "").strip()
    if not raw:
        raise UnsafeDatabaseConfig("DATABASE_URL rỗng.")

    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_DRIVERS:
        raise UnsafeDatabaseConfig(
            f"Driver kết nối {scheme or '(rỗng)'} không được phép. "
            f"Chỉ nhận: {sorted(ALLOWED_DRIVERS)}."
        )
    if parts.fragment:
        raise UnsafeDatabaseConfig("URL database không được chứa fragment (#...).")
    if ";" in parts.path:
        raise UnsafeDatabaseConfig("URL database không được chứa path param (;...).")

    host = parts.hostname or ""
    if not host:
        raise UnsafeDatabaseConfig("URL database thiếu host.")
    try:
        port = int(parts.port or 3306)
    except ValueError:
        raise UnsafeDatabaseConfig("URL database có port không hợp lệ.") from None
    if port < 1 or port > 65535:
        raise UnsafeDatabaseConfig(f"URL database có port ngoài phạm vi: {port}.")

    path = (parts.path or "").lstrip("/")
    if not path:
        raise UnsafeDatabaseConfig("URL database thiếu tên database.")
    if "/" in path:
        raise UnsafeDatabaseConfig(
            f"URL database có path không hợp lệ {path!r} (chỉ nhận một tên database)."
        )

    query_items = parse_qsl(parts.query, keep_blank_values=True)
    query: dict[str, str] = {}
    for key, value in query_items:
        lower_key = key.strip().lower()
        if lower_key not in SAFE_QUERY_PARAMS:
            # Không in value để tránh lộ secret trong log/báo cáo.
            raise UnsafeDatabaseConfig(
                f"URL database có query parameter không an toàn: {key!r}. "
                f"Chỉ cho phép: {sorted(SAFE_QUERY_PARAMS)}."
            )
        query[lower_key] = value

    user = unquote(parts.username or "")
    password = unquote(parts.password or "")
    if not user:
        raise UnsafeDatabaseConfig("URL database thiếu user.")

    return {
        "scheme": scheme,
        "host": host,
        "port": port,
        "database": path,
        "user": user,
        "password": password,
        "query": parts.query,
        "query_params": query,
    }


def _split_csv(raw: str | None) -> tuple[str, ...]:
    return tuple(
        item.strip().lower() for item in str(raw or "").split(",") if item.strip()
    )


def validate_allowlist(entries: Iterable[str]) -> frozenset[str]:
    """Allowlist container phải tường minh và **không** chứa host ra Internet."""
    accepted: set[str] = set()
    for entry in entries:
        value = _strip_brackets(str(entry or "")).strip().lower()
        if not value:
            continue
        kind = classify_host(value)
        if kind in {"loopback", "container-name", "private-ip"}:
            accepted.add(value)
            continue
        raise UnsafeDatabaseConfig(
            f"STOCKMATE_ALLOW_DB_HOSTS chứa host không được phép: {value!r} "
            f"({kind}). Chỉ nhận loopback/private IP/tên container nội bộ."
        )
    return frozenset(accepted)


def _resolve_local_host(
    *,
    env: str,
    host: str,
    allow_hosts: frozenset[str],
) -> None:
    """Chỉ loopback (luôn) hoặc host container/private IP có trong allowlist."""
    kind = classify_host(host)
    lower = _strip_brackets(host).strip().lower()

    if kind == "loopback":
        return
    if kind in {"container-name", "private-ip"} and lower in allow_hosts:
        return

    if kind == "hostname":
        reason = "hostname DNS bên ngoài (không tin DNS ngoài production)"
    elif kind in {"public-ip", "reserved"}:
        reason = f"IP công khai/ngoài môi trường test ({kind})"
    elif kind in {"unspecified", "link-local", "multicast"}:
        reason = f"địa chỉ không dùng để kết nối ({kind})"
    elif kind == "empty":
        reason = "host rỗng"
    elif kind == "private-ip":
        reason = "private IP không nằm trong allowlist container"
    elif kind == "container-name":
        reason = "tên container không nằm trong allowlist"
    else:  # pragma: no cover - defensive
        reason = f"host kind {kind}"

    allowed_preview = sorted({"127.0.0.1", "localhost", "::1"} | set(allow_hosts))
    raise UnsafeDatabaseConfig(
        f"{env} từ chối DB host {host!r} ({reason}). Chỉ cho phép: {allowed_preview}."
    )


def validate_database_config(
    *,
    app_env: object,
    host: str,
    port: int | str,
    database: str,
    user: str,
    password: str,
    database_url: str | None = None,
    allow_production: bool = False,
    extra_hosts: Iterable[str] = (),
) -> DatabaseConfigSummary:
    """Kiểm tra cấu hình đã resolve; raise ``UnsafeDatabaseConfig`` nếu sai."""
    env = normalize_app_env(app_env)

    resolved_host = str(host or "").strip()
    try:
        resolved_port = int(port)
    except (TypeError, ValueError):
        raise UnsafeDatabaseConfig(f"DB port không hợp lệ: {port!r}.") from None
    if resolved_port < 1 or resolved_port > 65535:
        raise UnsafeDatabaseConfig(f"DB port ngoài phạm vi: {resolved_port}.")
    resolved_db = str(database or "").strip()
    resolved_user = str(user or "").strip()
    resolved_password = str(password or "")
    driver = "mysql+pymysql"
    url_source = "DATABASE_URL" if (database_url or "").strip() else "DB_*"
    allow_hosts = validate_allowlist(extra_hosts)

    if (database_url or "").strip():
        parsed = parse_database_url(str(database_url))
        driver = parsed["scheme"]
        # DATABASE_URL phải khớp DB_* — chặn URL remote nhưng DB_HOST local.
        mismatches = []
        if parsed["host"].lower() != resolved_host.lower():
            mismatches.append("host")
        if int(parsed["port"]) != resolved_port:
            mismatches.append("port")
        if parsed["database"] != resolved_db:
            mismatches.append("database")
        if parsed["user"] and parsed["user"] != resolved_user:
            mismatches.append("user")
        if mismatches:
            raise UnsafeDatabaseConfig(
                "DATABASE_URL không khớp DB_* ở: " + ", ".join(mismatches) + "."
            )
        resolved_host = parsed["host"]
        resolved_port = int(parsed["port"])
        resolved_db = parsed["database"]
        resolved_user = parsed["user"] or resolved_user
        resolved_password = parsed["password"] or resolved_password

    if not resolved_host:
        raise UnsafeDatabaseConfig("Thiếu DB host.")
    if not resolved_db:
        raise UnsafeDatabaseConfig("Thiếu DB name.")
    if not resolved_user:
        raise UnsafeDatabaseConfig("Thiếu DB user.")

    user_lower = resolved_user.lower()


    if env == "production":
        if not allow_production:
            raise UnsafeDatabaseConfig(
                "Production DB yêu cầu bật tường minh STOCKMATE_ALLOW_PRODUCTION_DB=1."
            )
        if resolved_db != PRODUCTION_DB_NAME:
            raise UnsafeDatabaseConfig(
                f"APP_ENV=production nhưng DB_NAME={resolved_db!r} "
                f"(mong đợi {PRODUCTION_DB_NAME!r})."
            )
        if user_lower in FORBIDDEN_USERS:
            raise UnsafeDatabaseConfig(
                f"Production không được dùng user đặc quyền {resolved_user!r}."
            )
    else:
        if not resolved_password:
            raise UnsafeDatabaseConfig(
                f"{env} yêu cầu mật khẩu DB (không dùng tài khoản không mật khẩu)."
            )
        if user_lower in FORBIDDEN_USERS:
            raise UnsafeDatabaseConfig(
                f"{env} không được dùng user đặc quyền {resolved_user!r}."
            )

        if env == "testing":
            if not resolved_db.startswith(TEST_DB_PREFIX):
                raise UnsafeDatabaseConfig(
                    f"Testing chỉ dùng DB bắt đầu bằng {TEST_DB_PREFIX!r} "
                    f"(nhận {resolved_db!r})."
                )
            if not user_lower.startswith(TEST_DB_PREFIX):
                raise UnsafeDatabaseConfig(
                    f"Testing chỉ dùng user bắt đầu bằng {TEST_DB_PREFIX!r} "
                    f"(nhận {resolved_user!r})."
                )
        else:  # development
            if resolved_db == PRODUCTION_DB_NAME:
                raise UnsafeDatabaseConfig(
                    "Development không được dùng DB production 'stockmate'."
                )
            if not resolved_db.startswith(DEV_DB_PREFIXES):
                raise UnsafeDatabaseConfig(
                    "Development chỉ dùng DB 'stockmate_test*' hoặc 'stockmate_dev*' "
                    f"(nhận {resolved_db!r})."
                )
            if not (
                user_lower.startswith(TEST_DB_PREFIX)
                or user_lower.startswith("stockmate_dev")
            ):
                raise UnsafeDatabaseConfig(
                    "Development chỉ dùng user 'stockmate_test*'/'stockmate_dev*' "
                    f"(nhận {resolved_user!r})."
                )

        # R01.2: chỉ loopback, hoặc container/private IP trong allowlist tường minh.
        _resolve_local_host(env=env, host=resolved_host, allow_hosts=allow_hosts)

    return DatabaseConfigSummary(
        app_env=env,
        host=resolved_host,
        port=resolved_port,
        database=resolved_db,
        user=resolved_user,
        url_source=url_source,
        driver=driver,
    )


def validate_final_url(
    url: str,
    *,
    app_env: object,
    expected: DatabaseConfigSummary,
    expected_password: str | None = None,
    allow_production: bool = False,
    extra_hosts: Iterable[str] = (),
) -> DatabaseConfigSummary:
    """R01.1 — kiểm tra URL **cuối cùng** mà engine sẽ nhận.

    Không chỉ dựa vào ``settings.DB_*``: nếu ``sqlalchemy_url`` trỏ nơi khác
    (remote, driver khác, query param lạ) thì từ chối.
    """
    parsed = parse_database_url(url)
    summary = validate_database_config(
        app_env=app_env,
        host=parsed["host"],
        port=parsed["port"],
        database=parsed["database"],
        user=parsed["user"],
        password=parsed["password"],
        database_url=None,
        allow_production=allow_production,
        extra_hosts=extra_hosts,
    )

    comparisons = {
        "host": (summary.host.lower(), expected.host.lower()),
        "port": (int(summary.port), int(expected.port)),
        "database": (summary.database, expected.database),
        "user": (summary.user, expected.user),
    }
    mismatches = [name for name, (left, right) in comparisons.items() if left != right]
    if mismatches:
        raise UnsafeDatabaseConfig(
            "URL cuối cùng khác cấu hình đã xác minh ở: "
            + ", ".join(mismatches)
            + ". Từ chối tạo engine."
        )
    if summary.app_env != expected.app_env:
        raise UnsafeDatabaseConfig(
            "URL cuối cùng được xác minh ở APP_ENV khác cấu hình ban đầu."
        )
    if expected_password is not None and parsed["password"] != expected_password:
        raise UnsafeDatabaseConfig(
            "URL cuối cùng có credentials không khớp cấu hình đã xác minh."
        )

    return summary


def load_env_file(path: str | os.PathLike[str], *, required: bool = True) -> dict[str, str]:
    """Đọc file env KEY=VALUE. Thiếu file ⇒ mặc định raise (không fallback .env)."""
    from pathlib import Path

    env_path = Path(path)
    if not env_path.is_file():
        if required:
            raise UnsafeDatabaseConfig(
                f"Thiếu file cấu hình test {env_path.name}. "
                "Không fallback sang .env production."
            )
        return {}
    values: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def assert_safe_settings(settings: Any) -> DatabaseConfigSummary:
    """Áp guard cho object Settings hiện tại (đọc cờ allowlist từ env)."""
    return validate_database_config(
        app_env=getattr(settings, "APP_ENV", ""),
        host=getattr(settings, "DB_HOST", ""),
        port=getattr(settings, "DB_PORT", 0) or 0,
        database=getattr(settings, "DB_NAME", ""),
        user=getattr(settings, "DB_USER", ""),
        password=getattr(settings, "DB_PASSWORD", ""),
        database_url=getattr(settings, "DATABASE_URL", None),
        allow_production=os.environ.get(ALLOW_PRODUCTION_ENV) == "1",
        extra_hosts=_split_csv(os.environ.get(ALLOW_HOSTS_ENV)),
    )


def _expected_password_from_settings(settings: Any) -> str | None:
    """Mật khẩu tương ứng cấu hình đã xác minh (không bao giờ log giá trị)."""
    database_url = getattr(settings, "DATABASE_URL", None) or ""
    if str(database_url).strip():
        try:
            return parse_database_url(str(database_url))["password"]
        except UnsafeDatabaseConfig:
            return None
    return str(getattr(settings, "DB_PASSWORD", "") or "")


def create_safe_engine(
    settings: Any,
    engine_factory: Callable[..., Any],
    **engine_kwargs: Any,
) -> Any:
    """Kiểm tra cấu hình **và URL cuối cùng** TRƯỚC khi gọi engine_factory."""
    summary = assert_safe_settings(settings)

    # R01.1: URL cuối cùng phải được xác minh lại (không tin settings.DB_*).
    final_url = str(getattr(settings, "sqlalchemy_url", "") or "")
    validate_final_url(
        final_url,
        app_env=summary.app_env,
        expected=summary,
        expected_password=_expected_password_from_settings(settings),
        allow_production=os.environ.get(ALLOW_PRODUCTION_ENV) == "1",
        extra_hosts=_split_csv(os.environ.get(ALLOW_HOSTS_ENV)),
    )

    return engine_factory(final_url, **engine_kwargs)


__all__ = [
    "ALLOWED_DRIVERS",
    "ALLOW_HOSTS_ENV",
    "ALLOW_PRODUCTION_ENV",
    "APP_ENVS",
    "DatabaseConfigSummary",
    "HOST_KINDS",
    "LOOPBACK_HOSTS",
    "SAFE_QUERY_PARAMS",
    "UnsafeDatabaseConfig",
    "assert_safe_settings",
    "classify_host",
    "create_safe_engine",
    "is_loopback_host",
    "is_remote_host",
    "load_env_file",
    "normalize_app_env",
    "parse_database_url",
    "validate_allowlist",
    "validate_database_config",
    "validate_final_url",
]


