"""Alembic environment (Phase 02B).

- URL kết nối lấy từ ``app.core.config`` (không hardcode secret trong repo).
- Migration ưu tiên **additive** và có thể rollback (downgrade chỉ drop bảng do
  Phase 02B tạo ra, KHÔNG đụng bảng cũ).
"""

from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

# Cho phép import ``app.*`` khi chạy ``alembic`` từ thư mục StockMateApi.
BASE_DIR = Path(__file__).resolve().parents[1]
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.core.config import get_settings  # noqa: E402
from app.core.db_safety import assert_safe_settings  # noqa: E402
from app.db.database import Base  # noqa: E402
import app.models.models  # noqa: E402,F401  (đăng ký metadata)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Nạp URL từ cấu hình tập trung (đọc .env / biến môi trường).
settings = get_settings()
# Phase 05 / Task 00: migration dùng CÙNG guard với app — không migrate nhầm DB.
assert_safe_settings(settings)
# Alembic dùng configparser ⇒ phải escape '%' trong URL (mật khẩu có thể chứa %xx).
# Thiếu bước này, mật khẩu chứa '%' sẽ làm `alembic upgrade` crash
# (ValueError: invalid interpolation syntax) — phát hiện ở Phase 02C.
config.set_main_option("sqlalchemy.url", settings.sqlalchemy_url.replace("%", "%%"))

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
