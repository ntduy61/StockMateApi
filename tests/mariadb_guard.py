"""Guard an toàn cho integration test MariaDB (Phase 02C).

Nguyên tắc fail-safe:

1. Chỉ chạy khi biến môi trường ``STOCKMATE_MARIADB_TEST=1`` (hoặc có ``.env.test``
   đi kèm ``.env.test.example``). Nếu không ⇒ **skip** (ghi rõ NOT RUN).
2. Nếu đã bật nhưng cấu hình không hợp lệ ⇒ **raise ngay** (không skip im lặng).
3. Host **bắt buộc** loopback (``127.0.0.1``/``localhost``/``::1``).
4. Tên database **bắt buộc** bắt đầu bằng ``stockmate_test``.
5. Tên user **bắt buộc** bắt đầu bằng ``stockmate_test``.
6. Không bao giờ fallback về ``.env`` (production/remote) hay giá trị mặc định
   của ứng dụng. Mọi giá trị đến từ ``.env.test`` hoặc biến môi trường.
7. Sau khi kết nối, xác minh ``SELECT DATABASE()`` đúng database test trước khi
   cho phép bất kỳ lệnh ghi/xoá nào.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

BASE_DIR = Path(__file__).resolve().parents[1]
ENV_TEST_FILE = BASE_DIR / ".env.test"

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
DB_PREFIX = "stockmate_test"
USER_PREFIX = "stockmate_test"

SYSTEM_DATABASES = {
    "stockmate",
    "mysql",
    "information_schema",
    "performance_schema",
    "sys",
}


class UnsafeTestEnvironment(RuntimeError):
    """Cấu hình test không an toàn — dừng ngay, không fallback."""


@dataclass(frozen=True)
class MariaTestConfig:
    host: str
    port: int
    database: str
    user: str
    password: str
    migration_database: str
    jwt_secret: str

    def url_for(self, database: str | None = None) -> str:
        name = database or self.database
        _assert_database_name(name)
        return (
            f"mysql+pymysql://{quote_plus(self.user)}:{quote_plus(self.password)}"
            f"@{self.host}:{self.port}/{name}?charset=utf8mb4"
        )

    @property
    def url(self) -> str:
        return self.url_for(self.database)


def _read_env_file(path: Path) -> dict[str, str]:
    """Đọc ``.env.test`` (KEY=VALUE). Không bao giờ đọc ``.env`` của ứng dụng."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        if not (key.startswith("STOCKMATE_") or key.startswith("MARIADB_")):
            continue
        values[key] = value.strip().strip('"').strip("'")
    return values


def _assert_host(host: str) -> None:
    if host not in LOOPBACK_HOSTS:
        raise UnsafeTestEnvironment(
            f"TỪ CHỐI: host test {host!r} không phải loopback "
            f"({sorted(LOOPBACK_HOSTS)}). Không chạy integration test ngoài môi trường test local."
        )


def _assert_database_name(database: str) -> None:
    if database in SYSTEM_DATABASES:
        raise UnsafeTestEnvironment(
            f"TỪ CHỐI: {database!r} là database hệ thống/dự án — không được dùng cho test."
        )
    if not database.startswith(DB_PREFIX):
        raise UnsafeTestEnvironment(
            f"TỪ CHỐI: database {database!r} không bắt đầu bằng {DB_PREFIX!r}."
        )
    # R01.4: regression test KHÔNG được truncate database runtime đang giữ dữ liệu QA.
    if database.endswith("_runtime"):
        raise UnsafeTestEnvironment(
            f"TỪ CHỐI: {database!r} là database runtime (dữ liệu QA). "
            "Fixture regression chỉ dùng stockmate_test / stockmate_test_mig*."
        )


def load_config(*, required: bool = False) -> MariaTestConfig | None:
    """Nạp cấu hình MariaDB test.

    Trả ``None`` nếu integration test chưa được bật và ``required=False``.
    Raise ``UnsafeTestEnvironment`` nếu bật nhưng cấu hình sai/không an toàn.
    """
    file_values = _read_env_file(ENV_TEST_FILE)

    def get(key: str, default: str = "") -> str:
        return os.environ.get(key) or file_values.get(key, default)

    enabled = (
        os.environ.get("STOCKMATE_MARIADB_TEST") == "1"
        or file_values.get("STOCKMATE_MARIADB_TEST") == "1"
    )
    if not enabled:
        if required:
            raise UnsafeTestEnvironment(
                "Integration test MariaDB bị yêu cầu nhưng STOCKMATE_MARIADB_TEST != 1."
            )
        return None

    host = get("STOCKMATE_TEST_DB_HOST", "127.0.0.1")
    database = get("STOCKMATE_TEST_DB_NAME", DB_PREFIX)
    user = get("STOCKMATE_TEST_DB_USER", f"{USER_PREFIX}_user")
    password = get("STOCKMATE_TEST_DB_PASSWORD")
    port_raw = get("STOCKMATE_TEST_DB_PORT", "3306")
    migration_database = get("STOCKMATE_TEST_MIGRATION_DB_NAME", f"{DB_PREFIX}_mig")
    jwt_secret = get(
        "STOCKMATE_TEST_JWT_SECRET", "test-only-jwt-secret-0123456789abcdefghij"
    )

    try:
        port = int(port_raw)
    except ValueError:
        raise UnsafeTestEnvironment(f"Port test không hợp lệ: {port_raw!r}") from None

    _assert_host(host)
    _assert_database_name(database)
    _assert_database_name(migration_database)
    if not user.startswith(USER_PREFIX):
        raise UnsafeTestEnvironment(
            f"TỪ CHỐI: user {user!r} không bắt đầu bằng {USER_PREFIX!r}."
        )
    if not password:
        raise UnsafeTestEnvironment(
            "Thiếu STOCKMATE_TEST_DB_PASSWORD. Điền trong `.env.test` "
            "(copy từ `.env.test.example`) — KHÔNG dùng mật khẩu production."
        )

    return MariaTestConfig(
        host=host,
        port=port,
        database=database,
        user=user,
        password=password,
        migration_database=migration_database,
        jwt_secret=jwt_secret,
    )


def assert_connected_to_test_db(connection, expected_database: str) -> None:
    """Xác minh kết nối thật sự trỏ đúng database test trước khi ghi dữ liệu."""
    _assert_database_name(expected_database)
    with connection.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        current = cur.fetchone()[0]
    if current != expected_database:
        raise UnsafeTestEnvironment(
            f"TỪ CHỐI: kết nối đang trỏ database {current!r}, mong đợi {expected_database!r}."
        )


__all__ = [
    "DB_PREFIX",
    "ENV_TEST_FILE",
    "LOOPBACK_HOSTS",
    "MariaTestConfig",
    "UnsafeTestEnvironment",
    "assert_connected_to_test_db",
    "load_config",
]
