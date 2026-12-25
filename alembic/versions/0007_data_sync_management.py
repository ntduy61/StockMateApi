"""Bảng cho Data Sync Management — job engine, lịch, nguồn, worker, chất lượng (ADMIN05B).

Thay đổi **additive** — không sửa/xoá bảng cột hiện có, không DROP/TRUNCATE:

1. ``sync_jobs`` — hàng đợi job bền vững trong MariaDB (trạng thái PENDING …
   INTERRUPTED, lease + heartbeat, chống trùng bằng ``active_dedupe_key`` UNIQUE).
2. ``sync_job_items`` — từng mã/dataset của job (theo dõi tiến độ, retry riêng lẻ).
3. ``sync_job_logs`` — log vận hành của job (không chứa secret).
4. ``sync_schedules`` — lịch đồng bộ tự động (cron 5 trường, tz Asia/Ho_Chi_Minh).
5. ``data_sources`` — nguồn dữ liệu (CafeF, Vnstock…; nguồn chưa tích hợp =
   ``NOT_IMPLEMENTED``).
6. ``data_source_capabilities`` — capability từng nguồn thực sự hỗ trợ.
7. ``data_source_priorities`` — nguồn ưu tiên / dự phòng theo từng loại dữ liệu.
8. ``sync_workers`` — worker độc lập (heartbeat, trạng thái, capability).
9. ``data_quality_issues`` — vấn đề chất lượng dữ liệu (UNIQUE fingerprint).

Tương thích MariaDB 10.1.48: không dùng kiểu ``JSON``/``CHECK``/CTE/window;
mỗi bảng chỉ có 1 cột ``DATETIME DEFAULT CURRENT_TIMESTAMP``. Datetime nghiệp
vụ lưu UTC (naive). Online mode kiểm tra ``has_table`` ⇒ idempotent.
Downgrade chỉ drop đúng các bảng do migration này tạo.

Revision ID: 0007_data_sync_management
Revises: 0006_collector_sync_admin
Create Date: 2026-12-19
"""

from __future__ import annotations

from alembic import context, op
import sqlalchemy as sa

revision = "0007_data_sync_management"
down_revision = "0006_collector_sync_admin"
branch_labels = None
depends_on = None


def _online() -> bool:
    return not context.is_offline_mode()


def _inspector():
    return sa.inspect(op.get_bind())


def _has_table(name: str) -> bool:
    return _online() and _inspector().has_table(name)


def _create_sync_jobs() -> None:
    op.create_table(
        "sync_jobs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("job_type", sa.String(length=40), nullable=False),
        sa.Column("source_code", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default=sa.text("'PENDING'")),
        sa.Column("scope_type", sa.String(length=16), nullable=False, server_default=sa.text("'all'")),
        sa.Column("scope_value", sa.String(length=255), nullable=True),
        sa.Column("params", sa.Text(), nullable=True),
        sa.Column("active_dedupe_key", sa.String(length=191), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_by_username", sa.String(length=50), nullable=True),
        sa.Column("schedule_id", sa.BigInteger(), nullable=True),
        sa.Column("parent_job_id", sa.BigInteger(), nullable=True),
        sa.Column("total_items", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("processed_items", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("success_items", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("failed_items", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("skipped_items", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("records_updated", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("progress_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_retries", sa.Integer(), nullable=False, server_default=sa.text("2")),
        sa.Column("worker_id", sa.String(length=64), nullable=True),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(), nullable=True),
        sa.Column("cancel_requested", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("active_dedupe_key", name="uq_sync_jobs_active_dedupe"),
    )
    op.create_index("idx_sync_jobs_status_priority", "sync_jobs", ["status", "priority", "id"])
    op.create_index("idx_sync_jobs_type_created", "sync_jobs", ["job_type", "created_at"])
    op.create_index("idx_sync_jobs_status_heartbeat", "sync_jobs", ["status", "heartbeat_at"])
    op.create_index("idx_sync_jobs_schedule", "sync_jobs", ["schedule_id", "id"])

def _create_sync_job_items() -> None:
    op.create_table(
        "sync_job_items",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.BigInteger(), nullable=False),
        sa.Column("item_key", sa.String(length=64), nullable=False),
        sa.Column("symbol", sa.String(length=20), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'PENDING'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("records_updated", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_code", sa.String(length=40), nullable=True),
        sa.Column("message", sa.String(length=255), nullable=True),
        sa.Column("error_detail", sa.String(length=1000), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["job_id"], ["sync_jobs.id"], name="fk_sync_job_items_job", ondelete="CASCADE"),
        sa.UniqueConstraint("job_id", "item_key", name="uq_sync_job_items_job_key"),
    )
    op.create_index("idx_sync_job_items_job_status", "sync_job_items", ["job_id", "status"])
    op.create_index("idx_sync_job_items_symbol", "sync_job_items", ["symbol"])


def _create_sync_job_logs() -> None:
    op.create_table(
        "sync_job_logs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.BigInteger(), nullable=False),
        sa.Column("level", sa.String(length=10), nullable=False, server_default=sa.text("'INFO'")),
        sa.Column("message", sa.String(length=500), nullable=False),
        sa.Column("detail", sa.String(length=1000), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.ForeignKeyConstraint(["job_id"], ["sync_jobs.id"], name="fk_sync_job_logs_job", ondelete="CASCADE"),
    )
    op.create_index("idx_sync_job_logs_job", "sync_job_logs", ["job_id", "id"])
    op.create_index("idx_sync_job_logs_created", "sync_job_logs", ["created_at"])


def _create_sync_schedules() -> None:
    op.create_table(
        "sync_schedules",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("job_type", sa.String(length=40), nullable=False),
        sa.Column("source_code", sa.String(length=40), nullable=False),
        sa.Column("scope_type", sa.String(length=16), nullable=False, server_default=sa.text("'all'")),
        sa.Column("scope_value", sa.String(length=255), nullable=True),
        sa.Column("params", sa.Text(), nullable=True),
        sa.Column("cron_expression", sa.String(length=64), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False, server_default=sa.text("'Asia/Ho_Chi_Minh'")),
        sa.Column("enabled", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("last_run_at", sa.DateTime(), nullable=True),
        sa.Column("last_job_id", sa.BigInteger(), nullable=True),
        sa.Column("last_status", sa.String(length=20), nullable=True),
        sa.Column("last_error", sa.String(length=255), nullable=True),
        sa.Column("next_run_at", sa.DateTime(), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_by_username", sa.String(length=50), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    op.create_index("idx_sync_schedules_due", "sync_schedules", ["enabled", "next_run_at"])

def _create_data_sources() -> None:
    op.create_table(
        "data_sources",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("code", sa.String(length=40), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default=sa.text("'NOT_CONFIGURED'")),
        sa.Column("enabled", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("rate_limit_per_minute", sa.Integer(), nullable=False, server_default=sa.text("60")),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False, server_default=sa.text("15")),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("2")),
        sa.Column("delay_ms", sa.Integer(), nullable=False, server_default=sa.text("200")),
        sa.Column("credential_env", sa.String(length=64), nullable=True),
        sa.Column("notes", sa.String(length=255), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(), nullable=True),
        sa.Column("last_success_at", sa.DateTime(), nullable=True),
        sa.Column("last_error_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(length=255), nullable=True),
        sa.Column("last_test_status", sa.String(length=20), nullable=True),
        sa.Column("response_time_ms", sa.Integer(), nullable=True),
        sa.Column("total_requests", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("failed_requests", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("code", name="uq_data_sources_code"),
    )
    op.create_index("idx_data_sources_status", "data_sources", ["enabled", "priority"])


def _create_data_source_capabilities() -> None:
    op.create_table(
        "data_source_capabilities",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("capability", sa.String(length=40), nullable=False),
        sa.Column("supported", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.String(length=20), nullable=False, server_default=sa.text("'NOT_IMPLEMENTED'")),
        sa.Column("notes", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(["source_id"], ["data_sources.id"], name="fk_dsc_source", ondelete="CASCADE"),
        sa.UniqueConstraint("source_id", "capability", name="uq_data_source_capabilities"),
    )
    op.create_index("idx_dsc_capability", "data_source_capabilities", ["capability", "supported"])


def _create_data_source_priorities() -> None:
    op.create_table(
        "data_source_priorities",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("capability", sa.String(length=40), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("is_fallback", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("enabled", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.ForeignKeyConstraint(["source_id"], ["data_sources.id"], name="fk_dsp_source", ondelete="CASCADE"),
        sa.UniqueConstraint("capability", "source_id", name="uq_data_source_priorities"),
    )
    op.create_index("idx_dsp_capability_priority", "data_source_priorities", ["capability", "priority"])

def _create_sync_workers() -> None:
    op.create_table(
        "sync_workers",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("worker_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=True),
        sa.Column("version", sa.String(length=32), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'OFFLINE'")),
        sa.Column("enabled", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column("hostname", sa.String(length=128), nullable=True),
        sa.Column("capabilities", sa.Text(), nullable=True),
        sa.Column("max_concurrent_jobs", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("current_job_id", sa.BigInteger(), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(length=255), nullable=True),
        sa.Column("total_jobs", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("success_jobs", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("failed_jobs", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("worker_id", name="uq_sync_workers_worker_id"),
    )
    op.create_index("idx_sync_workers_status", "sync_workers", ["status", "last_heartbeat_at"])


def _create_data_quality_issues() -> None:
    op.create_table(
        "data_quality_issues",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("check_code", sa.String(length=40), nullable=False),
        sa.Column("severity", sa.String(length=10), nullable=False, server_default=sa.text("'MEDIUM'")),
        sa.Column("symbol", sa.String(length=20), nullable=True),
        sa.Column("source_code", sa.String(length=40), nullable=True),
        sa.Column("message", sa.String(length=500), nullable=False),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default=sa.text("'OPEN'")),
        sa.Column("check_run_id", sa.String(length=64), nullable=True),
        sa.Column("detected_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("last_seen_at", sa.DateTime(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("fingerprint", name="uq_data_quality_fingerprint"),
    )
    op.create_index("idx_dq_issues_status_severity", "data_quality_issues", ["status", "severity"])
    op.create_index("idx_dq_issues_check", "data_quality_issues", ["check_code", "status"])
    op.create_index("idx_dq_issues_symbol", "data_quality_issues", ["symbol"])


#: Thứ tự tạo bảng (cha trước con) + hàm DDL tương ứng.
_TABLE_BUILDERS = (
    ("sync_jobs", _create_sync_jobs),
    ("sync_job_items", _create_sync_job_items),
    ("sync_job_logs", _create_sync_job_logs),
    ("sync_schedules", _create_sync_schedules),
    ("data_sources", _create_data_sources),
    ("data_source_capabilities", _create_data_source_capabilities),
    ("data_source_priorities", _create_data_source_priorities),
    ("sync_workers", _create_sync_workers),
    ("data_quality_issues", _create_data_quality_issues),
)


def upgrade() -> None:
    for table_name, builder in _TABLE_BUILDERS:
        if _has_table(table_name):
            continue
        builder()


def downgrade() -> None:
    # Drop con trước cha để không vướng khóa ngoại.
    for table_name, _builder in reversed(_TABLE_BUILDERS):
        if _online() and not _has_table(table_name):
            continue
        op.drop_table(table_name)
