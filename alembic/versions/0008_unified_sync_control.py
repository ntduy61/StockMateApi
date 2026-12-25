"""Unified Sync Control (ADMIN05C) — khóa scheduler thống nhất + tài nguyên worker.

Thay đổi **additive** — không sửa/xoá dữ liệu nghiệp vụ, không DROP/TRUNCATE:

1. ``sync_control_locks`` — khóa có thời hạn dùng chung cho scheduler/worker/cron
   (chống 2 VPS/2 tiến trình chạy cùng lúc, không cần Redis).
2. ``sync_jobs``: thêm ``progress_message`` (bước đang chạy) và ``checkpoint``
   (tiến độ bền để job dài có thể tiếp tục sau khi bị phục hồi).
3. ``sync_job_items``: thêm ``last_heartbeat_at`` (theo dõi đơn vị đang xử lý).
4. ``sync_workers``: thêm ``transport``, ``platform``, số liệu tài nguyên thật
   (CPU/RAM/disk/load) và trạng thái SQLite outbox để Admin hiển thị trên UI.

Tương thích MariaDB 10.1.48: không JSON/CHECK/CTE/window; mỗi bảng chỉ 1 cột
``DATETIME DEFAULT CURRENT_TIMESTAMP``. Online mode kiểm tra cột/bảng ⇒ idempotent.
Downgrade chỉ bỏ đúng cột/bảng do migration này thêm.

Revision ID: 0008_unified_sync_control
Revises: 0007_data_sync_management
Create Date: 2026-12-21
"""

from __future__ import annotations

from alembic import context, op
import sqlalchemy as sa

revision = "0008_unified_sync_control"
down_revision = "0007_data_sync_management"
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


#: (bảng, cột, kiểu, server_default, NOT NULL)
_NEW_COLUMNS = (
    ("sync_jobs", "progress_message", sa.String(length=255), None, False),
    ("sync_jobs", "checkpoint", sa.Text(), None, False),
    ("sync_job_items", "last_heartbeat_at", sa.DateTime(), None, False),
    ("sync_workers", "transport", sa.String(length=16), sa.text("'db'"), True),
    ("sync_workers", "platform", sa.String(length=32), None, False),
    ("sync_workers", "cpu_percent", sa.Numeric(6, 2), None, False),
    ("sync_workers", "memory_percent", sa.Numeric(6, 2), None, False),
    ("sync_workers", "mem_used_bytes", sa.BigInteger(), None, False),
    ("sync_workers", "mem_total_bytes", sa.BigInteger(), None, False),
    ("sync_workers", "disk_percent", sa.Numeric(6, 2), None, False),
    ("sync_workers", "disk_free_bytes", sa.BigInteger(), None, False),
    ("sync_workers", "disk_total_bytes", sa.BigInteger(), None, False),
    ("sync_workers", "load_avg_1m", sa.Numeric(8, 2), None, False),
    ("sync_workers", "outbox_pending", sa.Integer(), sa.text("0"), True),
    ("sync_workers", "outbox_bytes", sa.BigInteger(), sa.text("0"), True),
    ("sync_workers", "outbox_dead", sa.Integer(), sa.text("0"), True),
    ("sync_workers", "last_error_at", sa.DateTime(), None, False),
)

_NEW_INDEXES = (
    ("sync_job_items", "idx_sync_job_items_item_key", ["job_id", "item_key"]),
    ("sync_workers", "idx_sync_workers_transport", ["transport", "status"]),
)


def _add_column(table: str, column: str, type_, server_default, not_null: bool) -> None:
    if _online() and not _inspector().has_table(table):
        return
    if _has_column(table, column):
        return
    kwargs: dict = {"nullable": not not_null}
    if server_default is not None:
        kwargs["server_default"] = server_default
    op.add_column(table, sa.Column(column, type_, **kwargs))


def _create_control_locks() -> None:
    if _has_table("sync_control_locks"):
        return
    op.create_table(
        "sync_control_locks",
        sa.Column("name", sa.String(length=64), primary_key=True),
        sa.Column("owner", sa.String(length=128), nullable=False),
        sa.Column("acquired_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("notes", sa.String(length=255), nullable=True),
    )
    op.create_index("idx_sync_control_locks_expires", "sync_control_locks", ["expires_at"])


def upgrade() -> None:
    for table, column, type_, server_default, not_null in _NEW_COLUMNS:
        _add_column(table, column, type_, server_default, not_null)
    _create_control_locks()
    for table, name, columns in _NEW_INDEXES:
        if _online() and not _inspector().has_table(table):
            continue
        if _has_index(table, name):
            continue
        op.create_index(name, table, columns)


def downgrade() -> None:
    for table, name, _columns in reversed(_NEW_INDEXES):
        if _online() and _has_index(table, name):
            op.drop_index(name, table_name=table)
    if _online() and _has_table("sync_control_locks"):
        op.drop_table("sync_control_locks")
    for table, column, _type, _default, _not_null in reversed(_NEW_COLUMNS):
        if _online() and _has_column(table, column):
            op.drop_column(table, column)
