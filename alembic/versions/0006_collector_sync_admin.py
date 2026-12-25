"""Mở rộng Collector cho quản trị đồng bộ + chất lượng dữ liệu (ADMIN05B).

Thay đổi **additive** — không sửa/xoá dữ liệu nghiệp vụ hiện có:

1. ``collector_jobs``: thêm ``lease_token`` (phân biệt từng lần claim),
   ``cancel_requested``, ``priority`` (thứ tự ưu tiên), các cột tiến độ.
2. ``collector_heartbeats``: thêm ``queue_dead`` + số liệu tài nguyên thật
   (CPU/RAM/disk/load) để trang quản trị vẽ biểu đồ từ heartbeat thật.
3. ``stocks``: thêm ``price_source_at`` (thời điểm dữ liệu nguồn CafeF),
   ``price_fetched_at`` (thời điểm collector lấy), ``price_updated_at`` để
   chống ghi đè bằng dữ liệu cũ và hiển thị độ mới.
4. Bảng mới ``collector_task_schedules`` — cấu hình lịch từng tác vụ đồng bộ.
5. Index phục vụ truy vấn quản trị + retention trên VPS 2GB.

Tương thích MariaDB 10.1.48: không dùng kiểu ``JSON``/``CHECK``/CTE/window;
mỗi bảng chỉ có 1 cột ``DATETIME DEFAULT CURRENT_TIMESTAMP``.
Online mode kiểm tra cột/tables hiện có ⇒ idempotent, chạy lại không lỗi.
Downgrade chỉ bỏ đúng cột/index/bảng do migration này thêm.

Revision ID: 0006_collector_sync_admin
Revises: 0005_collector_service
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import context, op
import sqlalchemy as sa

revision = "0006_collector_sync_admin"
down_revision = "0005_collector_service"
branch_labels = None
depends_on = None


def _online() -> bool:
    return not context.is_offline_mode()


def _inspector():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _online() and _inspector().has_table(name)


def _has_column(table: str, column: str) -> bool:
    if not _online() or not _inspector().has_table(table):
        return False
    return any(c.get("name") == column for c in _inspector().get_columns(table))


def _has_index(table: str, name: str) -> bool:
    if not _online() or not _inspector().has_table(table):
        return False
    return any(i.get("name") == name for i in _inspector().get_indexes(table))


#: (bảng, cột, kiểu SQLAlchemy, server_default, NOT NULL) — thêm nếu chưa có.
_NEW_COLUMNS = (
    ("collector_jobs", "lease_token", sa.String(length=64), None, False),
    ("collector_jobs", "cancel_requested", sa.SmallInteger(), sa.text("0"), True),
    ("collector_jobs", "priority", sa.Integer(), sa.text("100"), True),
    ("collector_jobs", "progress_current", sa.Integer(), sa.text("0"), True),
    ("collector_jobs", "progress_total", sa.Integer(), sa.text("0"), True),
    ("collector_jobs", "progress_message", sa.String(length=255), None, False),
    ("collector_jobs", "progress_updated_at", sa.DateTime(), None, False),
    ("collector_heartbeats", "queue_dead", sa.Integer(), sa.text("0"), True),
    ("collector_heartbeats", "cpu_percent", sa.Numeric(6, 2), None, False),
    ("collector_heartbeats", "memory_percent", sa.Numeric(6, 2), None, False),
    ("collector_heartbeats", "mem_used_bytes", sa.BigInteger(), None, False),
    ("collector_heartbeats", "mem_total_bytes", sa.BigInteger(), None, False),
    ("collector_heartbeats", "disk_percent", sa.Numeric(6, 2), None, False),
    ("collector_heartbeats", "disk_free_bytes", sa.BigInteger(), None, False),
    ("collector_heartbeats", "disk_total_bytes", sa.BigInteger(), None, False),
    ("collector_heartbeats", "load_avg_1m", sa.Numeric(8, 2), None, False),
    ("stocks", "price_source_at", sa.DateTime(), None, False),
    ("stocks", "price_fetched_at", sa.DateTime(), None, False),
    ("stocks", "price_updated_at", sa.DateTime(), None, False),
)


def _add_column(table: str, column: str, type_, server_default, not_null: bool) -> None:
    # Bảng nghiệp vụ (vd. ``stocks``) có thể được tạo ngoài Alembic (DB trống khi
    # chạy migration từ base) ⇒ chỉ ALTER khi bảng tồn tại, không tự tạo bảng.
    if _online() and not _inspector().has_table(table):
        return
    if _has_column(table, column):
        return
    kwargs: dict = {"nullable": not not_null}
    if server_default is not None:
        kwargs["server_default"] = server_default
    op.add_column(table, sa.Column(column, type_, **kwargs))


def _create_task_schedules() -> None:
    if _has_table("collector_task_schedules"):
        return
    op.create_table(
        "collector_task_schedules",
        sa.Column("task_name", sa.String(length=64), primary_key=True),
        sa.Column("enabled", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column("interval_minutes", sa.Integer(), nullable=False, server_default=sa.text("60")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("50")),
        sa.Column("window_start", sa.String(length=5), nullable=True),
        sa.Column("window_end", sa.String(length=5), nullable=True),
        sa.Column("business_days_only", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("symbol_limit", sa.Integer(), nullable=True),
        sa.Column("batch_size", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_by", sa.String(length=50), nullable=True),
    )


_NEW_INDEXES = (
    ("collector_jobs", "idx_collector_jobs_priority", ["status", "priority", "id"]),
    ("collector_jobs", "idx_collector_jobs_finished", ["status", "finished_at"]),
    ("collector_sync_results", "idx_collector_results_created", ["created_at"]),
    ("stocks", "idx_stocks_price_updated", ["price_updated_at"]),
)


def upgrade() -> None:
    for table, column, type_, server_default, not_null in _NEW_COLUMNS:
        _add_column(table, column, type_, server_default, not_null)
    _create_task_schedules()
    for table, name, columns in _NEW_INDEXES:
        if _online() and not _inspector().has_table(table):
            continue
        if _has_index(table, name):
            continue
        op.create_index(name, table, columns)


def downgrade() -> None:
    for table, name, _columns in reversed(_NEW_INDEXES):
        if _online() and not _has_index(table, name):
            continue
        op.drop_index(name, table_name=table)
    if _online() and not _has_table("collector_task_schedules"):
        pass
    else:
        op.drop_table("collector_task_schedules")
    for table, column, _type, _default, _not_null in reversed(_NEW_COLUMNS):
        if _online() and not _has_column(table, column):
            continue
        op.drop_column(table, column)
