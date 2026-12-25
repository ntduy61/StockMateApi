"""Nhật ký hoạt động quản trị (ADMIN02 → siết chặt ở ADMIN03).

Nguyên tắc bảo mật:

- **Không bao giờ** ghi mật khẩu, token, secret, cookie, hash token... vào log:
  ``sanitize_audit_metadata`` loại bỏ mọi khoá có tên nhạy cảm (đệ quy) và giới
  hạn độ dài để log không phình to.
- **Audit bắt buộc** (ADMIN03 / TASK 00): mọi thao tác quản trị **thay đổi dữ
  liệu** phải ghi nhật ký trong **cùng transaction** với nghiệp vụ. Nếu ghi
  nhật ký thất bại (ví dụ bảng ``admin_audit_logs`` chưa được tạo do migration
  0004 chưa chạy, hoặc lỗi ghi DB) ⇒ ``record_admin_audit`` ném
  ``AuditLogError``; caller **rollback** toàn bộ transaction và trả lỗi (503)
  ⇒ thao tác **không thành công** và dữ liệu không thay đổi.
- Chỉ những nơi **chỉ-đọc** hoặc không làm thay đổi dữ liệu nghiệp vụ mới được
  phép gọi ``required=False`` (giữ hành vi fail-safe cũ: ghi cảnh báo, trả
  ``False``).
- Ghi CÙNG transaction với thao tác nghiệp vụ (``commit=False``) khi caller tự
  commit để khóa tài khoản + thu hồi phiên + audit là một khối nhất quán.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.models import AdminAuditLog, User

logger = logging.getLogger(__name__)

#: Các hành động được ghi nhật ký (giá trị lưu trong cột ``action``).
ACTION_USER_LOCK = "user.lock"
ACTION_USER_UNLOCK = "user.unlock"
ACTION_USER_UPDATE = "user.update"
ACTION_SESSION_REVOKE = "session.revoke"
ACTION_SESSION_REVOKE_ALL = "session.revoke_all"
#: ADMIN03 — quản lý cổ phiếu (đối tượng là ``stocks``: ``target_username`` = mã CK).
ACTION_STOCK_UPDATE = "stock.update"
ACTION_STOCK_ACTIVATE = "stock.activate"
ACTION_STOCK_DEACTIVATE = "stock.deactivate"
#: ADMIN04 — quản lý tin tức / danh mục tin / thông báo hệ thống.
ACTION_NEWS_UPDATE = "news.update"
ACTION_NEWS_CATEGORY_CREATE = "news_category.create"
ACTION_NEWS_CATEGORY_UPDATE = "news_category.update"
ACTION_NOTIFICATION_BROADCAST = "notification.broadcast"
#: ADMIN05B — Trung tâm đồng bộ dữ liệu (collector).
ACTION_SYNC_RUN = "sync.run"
ACTION_SYNC_SCHEDULE_UPDATE = "sync.schedule.update"
ACTION_SYNC_JOB_CANCEL = "sync.job.cancel"
ACTION_SYNC_JOB_RETRY = "sync.job.retry"
#: ADMIN05B (Data Sync Management) — job engine / scheduler / nguồn / worker / chất lượng.
ACTION_SYNC_JOB_CREATE = "sync.job.create"
ACTION_SYNC_JOB_RETRY_FAILED = "sync.job.retry_failed"
ACTION_SYNC_SCHEDULE_CREATE = "sync.schedule.create"
ACTION_SYNC_SCHEDULE_TOGGLE = "sync.schedule.toggle"
ACTION_SYNC_SCHEDULE_RUN = "sync.schedule.run"
ACTION_DATASOURCE_UPDATE = "datasource.update"
ACTION_DATASOURCE_TOGGLE = "datasource.toggle"
ACTION_DATASOURCE_TEST = "datasource.test"
ACTION_DATASOURCE_PRIORITY = "datasource.priority"
ACTION_WORKER_TOGGLE = "worker.toggle"
ACTION_DATAQUALITY_CHECK = "dataquality.check"
ACTION_DATAQUALITY_RESYNC = "dataquality.resync"

#: Danh sách hành động hợp lệ (dùng cho filter API).
AUDIT_ACTIONS = (
    ACTION_USER_LOCK,
    ACTION_USER_UNLOCK,
    ACTION_USER_UPDATE,
    ACTION_SESSION_REVOKE,
    ACTION_SESSION_REVOKE_ALL,
    ACTION_STOCK_UPDATE,
    ACTION_STOCK_ACTIVATE,
    ACTION_STOCK_DEACTIVATE,
    ACTION_NEWS_UPDATE,
    ACTION_NEWS_CATEGORY_CREATE,
    ACTION_NEWS_CATEGORY_UPDATE,
    ACTION_NOTIFICATION_BROADCAST,
    ACTION_SYNC_RUN,
    ACTION_SYNC_SCHEDULE_UPDATE,
    ACTION_SYNC_JOB_CANCEL,
    ACTION_SYNC_JOB_RETRY,
    ACTION_SYNC_JOB_CREATE,
    ACTION_SYNC_JOB_RETRY_FAILED,
    ACTION_SYNC_SCHEDULE_CREATE,
    ACTION_SYNC_SCHEDULE_TOGGLE,
    ACTION_SYNC_SCHEDULE_RUN,
    ACTION_DATASOURCE_UPDATE,
    ACTION_DATASOURCE_TOGGLE,
    ACTION_DATASOURCE_TEST,
    ACTION_DATASOURCE_PRIORITY,
    ACTION_WORKER_TOGGLE,
    ACTION_DATAQUALITY_CHECK,
    ACTION_DATAQUALITY_RESYNC,
)

#: Thông báo trả cho client khi không ghi được nhật ký bắt buộc.
AUDIT_FAILURE_MESSAGE = (
    "Không ghi được nhật ký quản trị nên thao tác đã bị hủy. "
    "Vui lòng kiểm tra bảng admin_audit_logs (migration 0004) rồi thử lại."
)


class AuditLogError(RuntimeError):
    """Không ghi được nhật ký quản trị **bắt buộc** ⇒ caller phải rollback."""

#: Khoá bị coi là nhạy cảm ⇒ KHÔNG bao giờ ghi vào log.
_SENSITIVE_KEY_RE = re.compile(
    r"(pass(word|wd)?|secret|token|hash|authorization|cookie|credential|jwt|"
    r"api[_-]?key|otp|pin|session[_-]?key)",
    re.IGNORECASE,
)

#: Giới hạn kích thước metadata sau khi lọc (ký tự JSON).
MAX_DETAILS_CHARS = 4000
MAX_STRING_CHARS = 200
MAX_LIST_ITEMS = 20
MAX_DEPTH = 4


def _is_sensitive_key(key: str) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(key or ""))


def _clean_string(value: str) -> str:
    text = value.strip()
    if len(text) > MAX_STRING_CHARS:
        return text[: MAX_STRING_CHARS - 1] + "…"
    return text


def sanitize_audit_metadata(value: Any, *, depth: int = 0) -> Any:
    """Lọc đệ quy metadata: bỏ khoá nhạy cảm, chuẩn hoá kiểu, giới hạn kích thước."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _clean_string(value)
    if depth >= MAX_DEPTH:
        return "…"

    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            if _is_sensitive_key(key):
                continue
            result[key] = sanitize_audit_metadata(raw_value, depth=depth + 1)
            if len(result) >= MAX_LIST_ITEMS:
                break
        return result

    if isinstance(value, (list, tuple, set)):
        return [
            sanitize_audit_metadata(item, depth=depth + 1)
            for item in list(value)[:MAX_LIST_ITEMS]
        ]

    # Đối tượng lạ ⇒ chỉ giữ tên kiểu (không dump repr có thể chứa secret).
    return type(value).__name__


def serialize_audit_details(metadata: Any | None) -> str | None:
    """Chuyển metadata đã lọc thành chuỗi JSON an toàn (hoặc ``None``)."""
    if metadata is None:
        return None
    cleaned = sanitize_audit_metadata(metadata)
    text = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_DETAILS_CHARS:
        return json.dumps({"truncated": True}, ensure_ascii=False)
    return text


def record_admin_audit(
    db: Session,
    *,
    admin: User,
    action: str,
    target_user: User | None = None,
    target_user_id: int | None = None,
    target_username: str | None = None,
    metadata: dict[str, Any] | None = None,
    ip_address: str | None = None,
    commit: bool = False,
    required: bool = True,
) -> bool:
    """Ghi 1 dòng nhật ký quản trị. Trả ``True`` nếu ghi được.

    ``required=True`` (mặc định — ADMIN03/TASK 00): lỗi ghi nhật ký ⇒ ném
    ``AuditLogError`` để caller **rollback** toàn bộ transaction; thao tác
    nghiệp vụ **không** được commit khi audit thất bại.

    ``required=False``: giữ hành vi fail-safe cũ (chỉ ghi cảnh báo, trả
    ``False``) — chỉ dùng cho luồng không thay đổi dữ liệu nghiệp vụ.
    """
    entry = AdminAuditLog(
        admin_user_id=int(admin.id) if getattr(admin, "id", None) is not None else None,
        admin_username=getattr(admin, "username", None),
        action=(action or "")[:64],
        target_user_id=(
            int(target_user.id)
            if target_user is not None
            else (int(target_user_id) if target_user_id is not None else None)
        ),
        target_username=(
            target_user.username if target_user is not None else target_username
        ),
        details=serialize_audit_details(metadata),
        ip_address=(ip_address[:64] if ip_address else None),
    )
    try:
        with db.begin_nested():
            db.add(entry)
            db.flush()
        if commit:
            db.commit()
        return True
    except SQLAlchemyError as exc:
        logger.warning(
            "Không ghi được nhật ký quản trị (loại lỗi: %s) — "
            "bảng admin_audit_logs có thể chưa được tạo (migration 0004).",
            type(exc).__name__,
        )
        if required:
            # Caller PHẢI rollback để hủy mọi thay đổi nghiệp vụ trong cùng
            # transaction; không để thao tác thành công mà thiếu nhật ký.
            raise AuditLogError(AUDIT_FAILURE_MESSAGE) from exc
        return False


__all__ = [
    "ACTION_NEWS_CATEGORY_CREATE",
    "ACTION_NEWS_CATEGORY_UPDATE",
    "ACTION_NEWS_UPDATE",
    "ACTION_NOTIFICATION_BROADCAST",
    "ACTION_SESSION_REVOKE",
    "ACTION_SESSION_REVOKE_ALL",
    "ACTION_STOCK_ACTIVATE",
    "ACTION_STOCK_DEACTIVATE",
    "ACTION_STOCK_UPDATE",
    "ACTION_SYNC_JOB_CANCEL",
    "ACTION_SYNC_JOB_CREATE",
    "ACTION_SYNC_JOB_RETRY",
    "ACTION_SYNC_JOB_RETRY_FAILED",
    "ACTION_SYNC_RUN",
    "ACTION_SYNC_SCHEDULE_CREATE",
    "ACTION_SYNC_SCHEDULE_TOGGLE",
    "ACTION_SYNC_SCHEDULE_RUN",
    "ACTION_SYNC_SCHEDULE_UPDATE",
    "ACTION_DATASOURCE_PRIORITY",
    "ACTION_DATASOURCE_TEST",
    "ACTION_DATASOURCE_TOGGLE",
    "ACTION_DATASOURCE_UPDATE",
    "ACTION_DATAQUALITY_CHECK",
    "ACTION_DATAQUALITY_RESYNC",
    "ACTION_WORKER_TOGGLE",
    "ACTION_USER_LOCK",
    "ACTION_USER_UNLOCK",
    "ACTION_USER_UPDATE",
    "AUDIT_ACTIONS",
    "AUDIT_FAILURE_MESSAGE",
    "AuditLogError",
    "MAX_DETAILS_CHARS",
    "record_admin_audit",
    "sanitize_audit_metadata",
    "serialize_audit_details",
]
