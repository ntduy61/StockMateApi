"""API quản trị nội dung: tin tức, danh mục tin, tài liệu, cảnh báo giá, thông báo
(ADMIN04 / TASK 01–04).

- **Mọi endpoint** dùng ``Depends(require_admin)`` ⇒ kiểm tra quyền tại backend
  (anonymous 401, user thường 403).
- **Tin tức**: danh sách/tìm kiếm/lọc/phân trang backend, chi tiết, sửa thông tin
  được phép (audit cùng transaction), phát hiện tin trùng. **Không có DELETE**
  (405) và **không gửi lại Notify khi chỉnh sửa tin**.
- **Danh mục tin**: xem/tạo/sửa (kể cả ``is_active``) — không xóa cứng.
- **Tài liệu**: danh sách theo mã cổ phiếu + kiểm tra liên kết lỗi (tĩnh; HEAD
  tuỳ chọn có giới hạn, chỉ URL trong DB đã qua allowlist).
- **Cảnh báo giá / thông báo**: **chỉ đọc** — không sửa ``target_price`` của
  người dùng, không gửi thông báo, không trả push token.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.rate_limit import get_client_ip
from app.core.security import require_admin
from app.db.database import get_db
from app.models.models import User
from app.services.admin_alerts import (
    ALERT_STATUS_VALUES,
    get_admin_price_alert_detail,
    get_admin_price_alerts_summary,
    list_admin_price_alerts,
)
from app.services.admin_common import AdminActionError, MAX_PAGE_SIZE
from app.services.admin_documents import (
    MAX_LINK_CHECK_ITEMS,
    check_document_links,
    get_admin_documents_summary,
    list_admin_documents,
)
from app.services.admin_news import (
    get_admin_news_detail,
    get_admin_news_facets,
    list_admin_news,
    list_admin_news_duplicates,
    update_admin_news,
)
from app.services.admin_news import (
    FIELD_MAX_LENGTHS as NEWS_FIELD_MAX_LENGTHS,
)
from app.services.admin_news_categories import (
    create_admin_news_category,
    list_admin_news_categories,
    update_admin_news_category,
)
from app.services.admin_notifications import (
    get_admin_notification_detail,
    get_admin_notifications_summary,
    list_admin_notifications,
)
from app.services.admin_users import DEFAULT_PAGE_SIZE

router = APIRouter()


class AdminNewsUpdateRequest(BaseModel):
    """Thông tin được phép sửa của tin tức (trường khác bị bỏ qua)."""

    model_config = ConfigDict(extra="ignore")

    title: str | None = Field(default=None, max_length=NEWS_FIELD_MAX_LENGTHS["title"])
    summary: str | None = Field(
        default=None, max_length=NEWS_FIELD_MAX_LENGTHS["summary"]
    )
    content: str | None = Field(
        default=None, max_length=NEWS_FIELD_MAX_LENGTHS["content"]
    )
    category_id: int | None = None
    stock_symbol: str | None = Field(default=None, max_length=120)
    source_name: str | None = Field(
        default=None, max_length=NEWS_FIELD_MAX_LENGTHS["source_name"]
    )
    published_at: str | None = Field(default=None, max_length=40)
    thumbnail_url: str | None = Field(
        default=None, max_length=NEWS_FIELD_MAX_LENGTHS["thumbnail_url"]
    )
    content_type: str | None = Field(
        default=None, max_length=NEWS_FIELD_MAX_LENGTHS["content_type"]
    )


class AdminNewsCategoryCreateRequest(BaseModel):
    """Tạo danh mục tin mới."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=100)
    slug: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None


class AdminNewsCategoryUpdateRequest(BaseModel):
    """Sửa danh mục tin (kể cả bật/tắt hiển thị)."""

    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, max_length=100)
    slug: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None


def _http_error(exc: AdminActionError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


# ----------------------------------------------------------- Tin tức (TASK 01)
@router.get("/api/admin/news")
def admin_list_news(
    search: str | None = Query(None, max_length=100, description="Tiêu đề/mã/nguồn"),
    symbol: str | None = Query(None, max_length=20, description="Mã cổ phiếu"),
    category_id: int = Query(0, ge=0, description="0 = tất cả danh mục"),
    source: str | None = Query(None, max_length=50),
    date_from: date | None = Query(None, description="Từ ngày đăng (YYYY-MM-DD)"),
    date_to: date | None = Query(None, description="Đến ngày đăng (YYYY-MM-DD)"),
    duplicates_only: bool = Query(False, description="Chỉ tin có dấu hiệu trùng"),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    sort_by: Literal[
        "published_at", "created_at", "updated_at", "id", "title"
    ] = "published_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách tin tức thật từ bảng ``news`` — tìm kiếm/lọc/phân trang backend."""
    try:
        return list_admin_news(
            db,
            search=search,
            symbol=symbol,
            category_id=category_id,
            source=source,
            date_from=date_from,
            date_to=date_to,
            duplicates_only=duplicates_only,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/news/facets")
def admin_news_facets(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Giá trị bộ lọc thật (danh mục, nguồn, mã cổ phiếu) kèm số lượng."""
    return get_admin_news_facets(db)


@router.get("/api/admin/news/duplicates")
def admin_news_duplicates(
    kind: Literal["all", "source_url", "title_published_date"] = Query("all"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Phát hiện tin trùng theo URL nguồn / theo (tiêu đề, ngày đăng)."""
    return list_admin_news_duplicates(db, kind=kind, page=page, page_size=page_size)


@router.get("/api/admin/news/{news_id}")
def admin_news_detail(
    news_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Chi tiết tin tức + tệp đính kèm + tin trùng + lịch sử gửi thông báo."""
    try:
        return get_admin_news_detail(db, news_id)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.patch("/api/admin/news/{news_id}")
def admin_update_news(
    news_id: int,
    data: AdminNewsUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Sửa thông tin được phép của tin (audit cùng transaction; không gửi Notify)."""
    try:
        return update_admin_news(
            db,
            admin=admin,
            news_id=news_id,
            fields=data.model_dump(exclude_unset=True),
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ------------------------------------------------------ Danh mục tin (TASK 02)
@router.get("/api/admin/news-categories")
def admin_list_news_categories(
    include_inactive: bool = Query(True),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách danh mục tin kèm số tin trong mỗi danh mục."""
    try:
        return list_admin_news_categories(db, include_inactive=include_inactive)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.post("/api/admin/news-categories", status_code=201)
def admin_create_news_category(
    data: AdminNewsCategoryCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Tạo danh mục tin mới (không cho trùng slug; audit bắt buộc)."""
    try:
        return create_admin_news_category(
            db,
            admin=admin,
            fields=data.model_dump(exclude_unset=True),
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.patch("/api/admin/news-categories/{category_id}")
def admin_update_news_category(
    category_id: int,
    data: AdminNewsCategoryUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Sửa danh mục tin + bật/tắt ``is_active`` (mềm — không xóa)."""
    try:
        return update_admin_news_category(
            db,
            admin=admin,
            category_id=category_id,
            fields=data.model_dump(exclude_unset=True),
            ip_address=get_client_ip(request),
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# ----------------------------------------------------------- Tài liệu (TASK 02)
@router.get("/api/admin/documents")
def admin_list_documents(
    symbol: str | None = Query(None, max_length=20),
    file_type: str | None = Query(None, max_length=50),
    search: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Tài liệu/tệp đính kèm theo mã cổ phiếu (chỉ đọc)."""
    try:
        return list_admin_documents(
            db,
            symbol=symbol,
            file_type=file_type,
            search=search,
            page=page,
            page_size=page_size,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/documents/summary")
def admin_documents_summary(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Tổng quan tài liệu + liên kết thiếu/không an toàn (phân tích tĩnh)."""
    try:
        return get_admin_documents_summary(db)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/documents/link-check")
def admin_documents_link_check(
    symbol: str | None = Query(None, max_length=20),
    file_type: str | None = Query(None, max_length=50),
    limit: int = Query(50, ge=1, le=MAX_LINK_CHECK_ITEMS),
    verify: bool = Query(
        False,
        description="HEAD tới tối đa 10 URL trong DB đã qua allowlist (không tải nội dung)",
    ),
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Kiểm tra liên kết tài liệu lỗi/không an toàn (không nhận URL từ client)."""
    try:
        return check_document_links(
            db,
            symbol=symbol,
            file_type=file_type,
            limit=limit,
            verify=verify,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


# -------------------------------------------------------- Cảnh báo giá (TASK 03)
@router.get("/api/admin/price-alerts/summary")
def admin_price_alerts_summary(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Thống kê cảnh báo đang bật/đã kích hoạt/đã gửi/thất bại (chỉ đọc)."""
    try:
        return get_admin_price_alerts_summary(db)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/price-alerts")
def admin_list_price_alerts(
    search: str | None = Query(None, max_length=100, description="Tên đăng nhập/mã"),
    symbol: str | None = Query(None, max_length=20),
    status: Literal[
        "all", "enabled", "disabled", "triggered", "not_triggered"
    ] = Query("all", description="Trạng thái cảnh báo"),
    user_id: int | None = Query(None, ge=1),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    sort_by: Literal[
        "created_at", "updated_at", "triggered_at", "target_price", "symbol", "id"
    ] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách cảnh báo giá của người dùng (chỉ đọc — không sửa mức giá)."""
    if status not in set(ALERT_STATUS_VALUES):
        raise HTTPException(
            status_code=422, detail="Trạng thái cảnh báo không hợp lệ."
        )
    try:
        return list_admin_price_alerts(
            db,
            search=search,
            symbol=symbol,
            status=status,
            user_id=user_id,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/price-alerts/{alert_id}")
def admin_price_alert_detail(
    alert_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Chi tiết cảnh báo + lịch sử thông báo + bối cảnh giá (chỉ đọc)."""
    try:
        return get_admin_price_alert_detail(db, alert_id)
    except AdminActionError as exc:
        raise _http_error(exc)


# ---------------------------------------------------------- Thông báo (TASK 04)
@router.get("/api/admin/notifications/summary")
def admin_notifications_summary(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Thống kê giám sát thông báo/push (không lộ push token)."""
    try:
        return get_admin_notifications_summary(db)
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/notifications")
def admin_list_notifications(
    search: str | None = Query(
        None, max_length=100, description="Người nhận/tiêu đề/mã"
    ),
    user_id: int | None = Query(None, ge=1),
    notification_type: str | None = Query(None, max_length=30),
    push_status: Literal[
        "all", "sent", "failed", "pending", "processing", "none"
    ] = Query("all"),
    receipt_status: Literal["all", "ok", "error", "pending", "unknown"] = Query("all"),
    symbol: str | None = Query(None, max_length=20),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    sort_by: Literal["created_at", "push_sent_at", "id"] = "created_at",
    sort_order: Literal["asc", "desc"] = "desc",
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Danh sách thông báo kèm trạng thái gửi (chỉ đọc, không lộ token)."""
    try:
        return list_admin_notifications(
            db,
            search=search,
            user_id=user_id,
            notification_type=notification_type,
            push_status=push_status,
            receipt_status=receipt_status,
            symbol=symbol,
            date_from=date_from,
            date_to=date_to,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except AdminActionError as exc:
        raise _http_error(exc)


@router.get("/api/admin/notifications/{notification_id}")
def admin_notification_detail(
    notification_id: int,
    db: Session = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Chi tiết 1 thông báo (không có push token) + thống kê thiết bị người nhận."""
    try:
        return get_admin_notification_detail(db, notification_id)
    except AdminActionError as exc:
        raise _http_error(exc)
