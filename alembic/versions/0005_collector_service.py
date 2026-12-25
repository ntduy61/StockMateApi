"""Bảng cho StockMateCollector + hàng đợi thông báo bền vững (ADMIN05A).

Thay đổi **additive** — không sửa/xoá bảng cột hiện có:

1. ``collector_credentials`` — metadata credential collector (KHÔNG lưu secret;
   secret suy ra từ ``COLLECTOR_MASTER_KEY``). Thu hồi = tắt ``is_active``.
2. ``collector_request_nonces`` — chống replay (UNIQUE ``collector_id, nonce``).
3. ``collector_jobs`` — công việc đồng bộ có lease (chống chạy trùng).
4. ``collector_sync_results`` — lịch sử báo cáo kết quả đồng bộ của collector.
5. ``collector_heartbeats`` — heartbeat + thống kê hàng đợi local.
6. ``news_notify_queue`` — hàng đợi thông báo tin tức bền vững (UNIQUE ``news_id``),
   ghi **cùng transaction** với tin mới.

Tương thích MariaDB 10.1.48: không dùng kiểu ``JSON``, ``CHECK``, CTE/window;
mỗi bảng chỉ có 1 cột ``DATETIME DEFAULT CURRENT_TIMESTAMP``.

Online mode kiểm tra ``has_table`` ⇒ idempotent, chạy lại không lỗi.
Downgrade chỉ drop đúng các bảng do migration này tạo.
**Không chạy migration này trên production trong phase ADMIN05A.**

Revision ID: 0005_collector_service
Revises: 0004_admin_audit_logs
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import context, op
import sqlalchemy as sa

revision = "0005_collector_service"
down_revision = "0004_admin_audit_logs"
branch_labels = None
depends_on = None


def _online() -> bool:
    return not context.is_offline_mode()


def _inspector():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _online() and _inspector().has_table(name)


def _create_collector_credentials() -> None:
    op.create_table(
        "collector_credentials",
        sa.Column("collector_id", sa.String(length=64), primary_key=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("is_active", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(), nullable=True),
        sa.Column("last_ip", sa.String(length=64), nullable=True),
        sa.Column("notes", sa.String(length=255), nullable=True),
    )
    op.create_index(
        "idx_collector_credentials_active", "collector_credentials", ["is_active"]
    )


def _create_collector_request_nonces() -> None:
    op.create_table(
        "collector_request_nonces",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("collector_id", sa.String(length=64), nullable=False),
        sa.Column("nonce", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "collector_id", "nonce", name="uq_collector_request_nonces"
        ),
    )
    op.create_index(
        "idx_collector_nonces_expires", "collector_request_nonces", ["expires_at"]
    )


def _create_collector_jobs() -> None:
    op.create_table(
        "collector_jobs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("job_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'queued'")),
        sa.Column("collector_id", sa.String(length=64), nullable=True),
        sa.Column("payload", sa.Text(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("result", sa.Text(), nullable=True),
    )
    op.create_index(
        "idx_collector_jobs_status", "collector_jobs", ["status", "job_type"]
    )
    op.create_index(
        "idx_collector_jobs_lease", "collector_jobs", ["status", "lease_expires_at"]
    )
    op.create_index(
        "idx_collector_jobs_type_created", "collector_jobs", ["job_type", "created_at"]
    )


def _create_collector_sync_results() -> None:
    op.create_table(
        "collector_sync_results",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.BigInteger(), nullable=True),
        sa.Column("collector_id", sa.String(length=64), nullable=False),
        sa.Column("job_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("records_affected", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("failed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("duration_ms", sa.BigInteger(), nullable=True),
        sa.Column("message", sa.String(length=500), nullable=True),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
    )
    op.create_index(
        "idx_collector_results_collector",
        "collector_sync_results",
        ["collector_id", "created_at"],
    )
    op.create_index(
        "idx_collector_results_job", "collector_sync_results", ["job_id"]
    )


def _create_collector_heartbeats() -> None:
    op.create_table(
        "collector_heartbeats",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("collector_id", sa.String(length=64), nullable=False),
        sa.Column("collected_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("queue_pending", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("queue_bytes", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_error", sa.String(length=255), nullable=True),
        sa.Column("version", sa.String(length=32), nullable=True),
        sa.Column("hostname", sa.String(length=128), nullable=True),
        sa.Column("uptime_seconds", sa.BigInteger(), nullable=True),
    )
    op.create_index(
        "idx_collector_heartbeats_collector",
        "collector_heartbeats",
        ["collector_id", "collected_at"],
    )
    op.create_index(
        "idx_collector_heartbeats_time", "collector_heartbeats", ["collected_at"]
    )


def _create_news_notify_queue() -> None:
    op.create_table(
        "news_notify_queue",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("news_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("news_id", name="uq_news_notify_queue_news"),
    )
    op.create_index(
        "idx_news_notify_queue_status", "news_notify_queue", ["status", "next_retry_at"]
    )


#: Thứ tự tạo bảng + hàm DDL tương ứng.
_TABLE_BUILDERS = (
    ("collector_credentials", _create_collector_credentials),
    ("collector_request_nonces", _create_collector_request_nonces),
    ("collector_jobs", _create_collector_jobs),
    ("collector_sync_results", _create_collector_sync_results),
    ("collector_heartbeats", _create_collector_heartbeats),
    ("news_notify_queue", _create_news_notify_queue),
)


def upgrade() -> None:
    for table_name, builder in _TABLE_BUILDERS:
        if _has_table(table_name):
            continue
        builder()


def downgrade() -> None:
    for table_name, _builder in reversed(_TABLE_BUILDERS):
        if _online() and not _has_table(table_name):
            continue
        op.drop_table(table_name)
