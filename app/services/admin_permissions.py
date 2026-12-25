"""Danh mục quyền cho Data Sync Management (ADMIN05B.14).

Hệ thống phân quyền hiện tại của StockMate Admin là **theo vai trò**
(``users.role == "admin"`` qua ``require_admin``) — chưa có bảng RBAC chi tiết.
Module này chuẩn hoá tên quyền theo spec và cung cấp dependency
``require_permission`` để mọi endpoint kiểm tra quyền **tại backend**:

- Chưa đăng nhập ⇒ 401 (như ``require_admin``).
- Người dùng thường ⇒ 403.
- Admin ⇒ được phép toàn bộ quyền trong catalog (đúng hành vi hiện tại).
- Khi bổ sung RBAC chi tiết sau này chỉ cần thay hàm ``has_permission`` —
  không phải sửa endpoint.
"""

from __future__ import annotations

from typing import Callable

from fastapi import Depends, HTTPException

from app.core.security import require_admin
from app.models.models import User

PERM_SYNC_VIEW = "sync.view"
PERM_SYNC_EXECUTE = "sync.execute"
PERM_SYNC_CANCEL = "sync.cancel"
PERM_SYNC_RETRY = "sync.retry"
PERM_SYNC_SCHEDULE_MANAGE = "sync.schedule.manage"
PERM_DATASOURCE_VIEW = "datasource.view"
PERM_DATASOURCE_MANAGE = "datasource.manage"
PERM_DATASOURCE_TEST = "datasource.test"
PERM_WORKER_VIEW = "worker.view"
PERM_WORKER_MANAGE = "worker.manage"
PERM_DATAQUALITY_VIEW = "dataquality.view"
PERM_DATAQUALITY_EXECUTE = "dataquality.execute"

#: Catalog quyền (mã → mô tả tiếng Việt) — dùng cho tài liệu/UI/test.
PERMISSIONS: dict[str, str] = {
    PERM_SYNC_VIEW: "Xem dashboard, tác vụ, lịch sử đồng bộ",
    PERM_SYNC_EXECUTE: "Tạo tác vụ đồng bộ thủ công",
    PERM_SYNC_CANCEL: "Hủy / yêu cầu dừng tác vụ đồng bộ",
    PERM_SYNC_RETRY: "Retry toàn bộ hoặc mã thất bại",
    PERM_SYNC_SCHEDULE_MANAGE: "Tạo/sửa/bật-tắt/chạy lịch đồng bộ",
    PERM_DATASOURCE_VIEW: "Xem nguồn dữ liệu",
    PERM_DATASOURCE_MANAGE: "Sửa cấu hình nguồn dữ liệu, bật/tắt nguồn",
    PERM_DATASOURCE_TEST: "Kiểm tra kết nối nguồn dữ liệu",
    PERM_WORKER_VIEW: "Xem danh sách Worker",
    PERM_WORKER_MANAGE: "Bật/tắt Worker",
    PERM_DATAQUALITY_VIEW: "Xem vấn đề chất lượng dữ liệu",
    PERM_DATAQUALITY_EXECUTE: "Chạy kiểm tra / đồng bộ lại từ vấn đề",
}

#: Quyền mặc định của vai trò ``admin`` (toàn bộ catalog).
_ADMIN_ROLE_PERMISSIONS: frozenset[str] = frozenset(PERMISSIONS)

#: Quyền mặc định của vai trò ``user`` (không có quyền quản trị nào).
_USER_ROLE_PERMISSIONS: frozenset[str] = frozenset()


def permissions_for_role(role: str | None) -> frozenset[str]:
    if (role or "").strip().lower() == "admin":
        return _ADMIN_ROLE_PERMISSIONS
    return _USER_ROLE_PERMISSIONS


def has_permission(user: User | None, permission: str) -> bool:
    if user is None or not getattr(user, "is_active", False):
        return False
    return permission in permissions_for_role(getattr(user, "role", None))


def require_permission(permission: str) -> Callable[..., User]:
    """Dependency FastAPI: yêu cầu quyền cụ thể (kiểm tra 100% ở backend)."""
    if permission not in PERMISSIONS:
        raise ValueError(f"Quyền không hợp lệ: {permission}")

    def _dependency(admin: User = Depends(require_admin)) -> User:
        if not has_permission(admin, permission):
            raise HTTPException(
                status_code=403,
                detail="Bạn không có quyền thực hiện thao tác này",
            )
        return admin

    return _dependency


__all__ = [
    "PERMISSIONS",
    "PERM_DATASOURCE_MANAGE",
    "PERM_DATASOURCE_TEST",
    "PERM_DATASOURCE_VIEW",
    "PERM_DATAQUALITY_EXECUTE",
    "PERM_DATAQUALITY_VIEW",
    "PERM_SYNC_CANCEL",
    "PERM_SYNC_EXECUTE",
    "PERM_SYNC_RETRY",
    "PERM_SYNC_SCHEDULE_MANAGE",
    "PERM_SYNC_VIEW",
    "PERM_WORKER_MANAGE",
    "PERM_WORKER_VIEW",
    "has_permission",
    "permissions_for_role",
    "require_permission",
]
