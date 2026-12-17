"""Cảnh báo giá UP/DOWN + trạng thái giao push có thể phục hồi (Phase 02E).

Thay đổi **additive** (không xoá/không đổi kiểu cột cũ):

1. ``price_alerts.direction`` — ``UP`` / ``DOWN``, mặc định ``DOWN`` để giữ hành vi
   cũ (``current_price <= target_price``). Không có ``BOTH`` vì với cùng một ngưỡng
   ``UP OR DOWN`` luôn đúng ⇒ mọi cảnh báo sẽ kích hoạt ngay.
2. ``notifications`` — thêm trạng thái giao push có thể phục hồi:
   ``push_attempts``, ``push_next_retry_at`` (lease + backoff),
   ``push_ticket_id`` (ticket Expo, **không** phải token), ``push_receipt_status``.
   Trạng thái dùng lại cột ``push_status`` hiện có
   (``pending`` / ``processing`` / ``sent`` / ``failed``).
3. ``news_push_logs`` — ``status``, ``attempts``, ``next_retry_at``, ``ticket_id``
   để retry có giới hạn thay vì xoá log rồi gửi lại vô hạn.

Nguyên tắc an toàn:

- Online mode: kiểm tra bảng/cột bằng inspector ⇒ **idempotent**, chạy lại không lỗi.
- Bảng không tồn tại (DB chỉ có schema sessions) ⇒ bỏ qua, không tự tạo bảng nghiệp vụ.
- Downgrade chỉ xoá cột/index do migration này thêm; không đụng dữ liệu khác.
- Không chạy migration này trên production trong Phase 02E.

Revision ID: 0003_alert_direction_push
Revises: 0002_session_token_history
Create Date: 2026-12-12
"""

from __future__ import annotations

from alembic import context, op
import sqlalchemy as sa

revision = "0003_alert_direction_push"
down_revision = "0002_session_token_history"
branch_labels = None
depends_on = None


def _online() -> bool:
    return not context.is_offline_mode()


def _inspector():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _online() and _inspector().has_table(name)


def _columns(name: str) -> set[str]:
    if not _has_table(name):
        return set()
    return {column["name"] for column in _inspector().get_columns(name)}



#: (table, column, DDL) — DDL chỉ dùng cho offline mode (MariaDB).
COLUMN_PLAN = [
    (
        "price_alerts",
        "direction",
        "ALTER TABLE price_alerts ADD COLUMN direction "
        "VARCHAR(10) NOT NULL DEFAULT 'DOWN'",
    ),
    (
        "notifications",
        "push_attempts",
        "ALTER TABLE notifications ADD COLUMN push_attempts INT NOT NULL DEFAULT 0",
    ),
    (
        "notifications",
        "push_next_retry_at",
        "ALTER TABLE notifications ADD COLUMN push_next_retry_at DATETIME NULL",
    ),
    (
        "notifications",
        "push_ticket_id",
        "ALTER TABLE notifications ADD COLUMN push_ticket_id VARCHAR(128) NULL",
    ),
    (
        "notifications",
        "push_receipt_status",
        "ALTER TABLE notifications ADD COLUMN push_receipt_status VARCHAR(20) NULL",
    ),
    (
        "news_push_logs",
        "status",
        "ALTER TABLE news_push_logs ADD COLUMN status "
        "VARCHAR(20) NOT NULL DEFAULT 'pending'",
    ),
    (
        "news_push_logs",
        "attempts",
        "ALTER TABLE news_push_logs ADD COLUMN attempts INT NOT NULL DEFAULT 0",
    ),
    (
        "news_push_logs",
        "next_retry_at",
        "ALTER TABLE news_push_logs ADD COLUMN next_retry_at DATETIME NULL",
    ),
    (
        "news_push_logs",
        "ticket_id",
        "ALTER TABLE news_push_logs ADD COLUMN ticket_id VARCHAR(128) NULL",
    ),
    (
        "news_push_logs",
        "receipt_status",
        "ALTER TABLE news_push_logs ADD COLUMN receipt_status VARCHAR(20) NULL",
    ),
    (
        "push_devices",
        "last_ticket_id",
        "ALTER TABLE push_devices ADD COLUMN last_ticket_id VARCHAR(128) NULL",
    ),
]

COLUMN_TYPES = {
    ("price_alerts", "direction"): sa.String(length=10),
    ("notifications", "push_attempts"): sa.Integer(),
    ("notifications", "push_next_retry_at"): sa.DateTime(),
    ("notifications", "push_ticket_id"): sa.String(length=128),
    ("notifications", "push_receipt_status"): sa.String(length=20),
    ("news_push_logs", "status"): sa.String(length=20),
    ("news_push_logs", "attempts"): sa.Integer(),
    ("news_push_logs", "next_retry_at"): sa.DateTime(),
    ("news_push_logs", "ticket_id"): sa.String(length=128),
    ("news_push_logs", "receipt_status"): sa.String(length=20),
    ("push_devices", "last_ticket_id"): sa.String(length=128),
}

CREATE_DEFAULTS = {
    ("price_alerts", "direction"): sa.text("'DOWN'"),
    ("notifications", "push_attempts"): sa.text("0"),
    ("news_push_logs", "status"): sa.text("'pending'"),
    ("news_push_logs", "attempts"): sa.text("0"),
}

INDEX_PLAN = [
    (
        "notifications",
        "idx_notifications_push_retry",
        ["push_status", "push_next_retry_at"],
    ),
    (
        "news_push_logs",
        "idx_news_push_logs_retry",
        ["status", "next_retry_at"],
    ),
    (
        "push_devices",
        "idx_push_devices_ticket",
        ["last_ticket_id"],
    ),
]


def _indexes(name: str) -> set[str]:
    if not _has_table(name):
        return set()
    return {index["name"] for index in _inspector().get_indexes(name)}



def upgrade() -> None:
    if not _online():
        for _table, _column, ddl in COLUMN_PLAN:
            op.execute(ddl)
        op.execute(
            "CREATE INDEX idx_notifications_push_retry "
            "ON notifications (push_status, push_next_retry_at)"
        )
        op.execute(
            "CREATE INDEX idx_news_push_logs_retry "
            "ON news_push_logs (status, next_retry_at)"
        )
        op.execute(
            "CREATE INDEX idx_push_devices_ticket ON push_devices (last_ticket_id)"
        )
        return

    existing_tables = set(_inspector().get_table_names())

    for table, column, _ddl in COLUMN_PLAN:
        if table not in existing_tables:
            # DB chỉ có schema sessions (hoặc bảng nghiệp vụ do hệ thống khác quản lý).
            continue
        if column in _columns(table):
            continue
        op.add_column(
            table,
            sa.Column(
                column,
                COLUMN_TYPES[(table, column)],
                nullable=False if (table, column) in CREATE_DEFAULTS else True,
                server_default=CREATE_DEFAULTS.get((table, column)),
            ),
        )

    for table, index_name, columns in INDEX_PLAN:
        if table not in existing_tables:
            continue
        if index_name in _indexes(table):
            continue
        op.create_index(index_name, table, columns)


def downgrade() -> None:
    if not _online():
        for table, index_name, _columns_ in reversed(INDEX_PLAN):
            op.execute(f"DROP INDEX {index_name} ON {table}")
        for table, column, _ddl in reversed(COLUMN_PLAN):
            op.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        return

    for table, index_name, _columns_ in reversed(INDEX_PLAN):
        if index_name in _indexes(table):
            op.drop_index(index_name, table_name=table)

    for table, column, _ddl in reversed(COLUMN_PLAN):
        if column in _columns(table):
            op.drop_column(table, column)
