"""Quản lý tài liệu & tệp đính kèm theo mã cổ phiếu (ADMIN04 / TASK 02).

Phạm vi:

- **Xem** danh sách tài liệu (bảng ``news_attachments`` gắn với ``news`` theo mã
  cổ phiếu) — báo cáo tài chính / tài liệu PDF / tệp đính kèm hiện có.
- **Kiểm tra liên kết lỗi**: phân tích tĩnh URL (HTTPS? host trong allowlist của
  proxy PDF? có ``user:pass@``? IP literal? quá dài?) — **không gọi mạng**.
- Tuỳ chọn **HEAD** (chỉ khi admin yêu cầu, tối đa ``MAX_NETWORK_VERIFY`` URL
  mỗi lần) trên các URL **lấy từ DB** và đã qua allowlist của ``pdf_proxy``
  (SSRF guard). Không follow redirect, không đọc body, **không ghi đĩa** ⇒
  không tải/lưu hàng loạt file PDF trên VPS.
- Server **không bao giờ** nhận URL từ client để tải: chỉ phân tích URL đã có
  trong database. Client chỉ truyền bộ lọc (``symbol``/``file_type``/``search``).
- **Chỉ đọc** — không sửa/xóa tài liệu, không đổi ``file_url``.
- Không có cột trạng thái trong ``news_attachments`` ⇒ không hỗ trợ ẩn/hiện.
"""

from __future__ import annotations

import ipaddress
import logging
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services.admin_common import (
    AdminActionError,
    clamp_page,
    escape_like,
    total_pages,
)
from app.services.admin_dashboard import iso_datetime
from app.services.admin_users import DEFAULT_PAGE_SIZE

logger = logging.getLogger(__name__)

#: Cỡ trang tối đa cho danh sách tài liệu.
MAX_DOCUMENT_PAGE_SIZE = 100
#: Giới hạn số tài liệu trả về cho 1 lần kiểm tra liên kết.
MAX_LINK_CHECK_ITEMS = 100
#: Giới hạn số URL được phép kiểm tra mạng (HEAD) trong 1 lần.
MAX_NETWORK_VERIFY = 10
#: Giới hạn số tệp đính kèm được quét khi tính thống kê tổng quan.
SUMMARY_SCAN_LIMIT = 5000
#: Giới hạn URL được chấp nhận (giống ``pdf_proxy.MAX_URL_LENGTH``).
MAX_URL_LENGTH = 4096
#: Cổng HTTPS chuẩn.
ALLOWED_PORTS = (443,)
#: Mã lỗi liên kết + nhãn tiếng Việt (trả kèm để UI hiển thị thống nhất).
ISSUE_LABELS = {
    "missing_url": "Thiếu URL tệp",
    "too_long": "URL quá dài",
    "malformed": "URL không hợp lệ",
    "not_https": "Không dùng HTTPS",
    "credentials_in_url": "URL chứa thông tin đăng nhập",
    "no_host": "URL thiếu tên miền",
    "ip_literal": "URL dùng địa chỉ IP trực tiếp",
    "port_not_allowed": "Cổng không được phép",
    "host_not_allowed": "Tên miền không nằm trong allowlist tài liệu",
    "orphan_news": "Bản ghi đính kèm không còn tin tức tương ứng",
}

#: Hàm kiểm tra mạng (inject trong test — mặc định dùng HEAD an toàn).
Probe = Callable[[str], dict[str, Any]]


def _allowed_hosts() -> tuple[str, ...]:
    try:
        return get_settings().pdf_proxy_allowed_hosts
    except Exception:  # noqa: BLE001
        return ()


def _normalize_host(hostname: str) -> str:
    host = hostname.strip().rstrip(".").lower()
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        host = host.encode("idna").decode("ascii")
    return host


def analyze_document_url(
    raw_url: Any, allowed_hosts: tuple[str, ...] | None = None
) -> dict[str, Any]:
    """Phân tích tĩnh URL tài liệu (KHÔNG gọi mạng, KHÔNG tải nội dung)."""
    hosts = tuple(h.lower() for h in (allowed_hosts if allowed_hosts is not None else _allowed_hosts()))
    issues: list[str] = []
    host: str | None = None

    if raw_url is None or not str(raw_url).strip():
        return {"ok": False, "issues": ["missing_url"], "host": None}

    url = str(raw_url).strip()
    if len(url) > MAX_URL_LENGTH:
        issues.append("too_long")
    try:
        parts = urlsplit(url)
    except ValueError:
        return {"ok": False, "issues": ["malformed"], "host": None}

    if parts.scheme.lower() != "https":
        issues.append("not_https")
    if parts.username or parts.password:
        issues.append("credentials_in_url")
    if parts.hostname is None:
        issues.append("no_host")
    else:
        host = _normalize_host(parts.hostname)
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            issues.append("ip_literal")
        try:
            port = parts.port or 443
        except ValueError:
            port = None
            issues.append("malformed")
        if port is not None and port not in ALLOWED_PORTS:
            issues.append("port_not_allowed")
        if host not in hosts:
            issues.append("host_not_allowed")

    return {"ok": not issues, "issues": issues, "host": host}


def _default_head_probe(url: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """HEAD an toàn tới URL đã qua allowlist + chống SSRF của ``pdf_proxy``.

    - Chỉ dùng **HEAD** (không đọc body, không ghi đĩa, không follow redirect).
    - Validate lại allowlist + IP public (chống DNS rebinding) trước khi kết nối.
    """
    from app.core import pdf_proxy

    try:
        target = pdf_proxy.validate_target(url)
    except pdf_proxy.PdfProxyError as exc:
        return {
            "reachable": False,
            "status_code": None,
            "error": "blocked",
            "blocked_status": exc.status_code,
        }
    except Exception:  # noqa: BLE001
        return {"reachable": False, "status_code": None, "error": "validate_failed"}

    connection = None
    try:
        connection = pdf_proxy.PinnedHTTPSConnection(
            target.host, target.ip, target.port, timeout=timeout
        )
        connection.request(
            "HEAD",
            target.request_path,
            headers={
                "User-Agent": "Mozilla/5.0 (StockMate Admin link check)",
                "Accept": "*/*",
                "Accept-Encoding": "identity",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        status = int(getattr(response, "status", 0) or 0)
        try:
            response.close()
        except Exception:  # noqa: BLE001
            pass
        return {
            "reachable": 200 <= status < 400,
            "status_code": status,
            "error": None if 200 <= status < 400 else f"http_{status}",
        }
    except Exception as exc:  # noqa: BLE001
        logger.info("HEAD kiểm tra liên kết tài liệu thất bại (%s)", type(exc).__name__)
        return {"reachable": False, "status_code": None, "error": "unreachable"}
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass


def _symbol_filter(symbol: str, params: dict[str, Any]) -> str:
    """Điều kiện khớp mã trong ``news.stock_symbol`` (chuỗi có thể nhiều mã)."""
    sym = symbol.strip().upper()
    params["doc_sym"] = sym
    params["doc_sym_first"] = f"{sym},%"
    params["doc_sym_mid"] = f"%,{sym},%"
    params["doc_sym_last"] = f"%,{sym}"
    return (
        "(n.stock_symbol = :doc_sym OR n.stock_symbol LIKE :doc_sym_first "
        "OR n.stock_symbol LIKE :doc_sym_mid OR n.stock_symbol LIKE :doc_sym_last)"
    )


def _document_filters(
    *,
    symbol: str | None,
    file_type: str | None,
    search: str | None,
) -> tuple[list[str], dict[str, Any]]:
    conditions: list[str] = []
    params: dict[str, Any] = {}

    if (symbol or "").strip():
        conditions.append(_symbol_filter(str(symbol), params))

    file_term = (file_type or "").strip()
    if file_term and file_term.lower() != "all":
        params["file_type"] = file_term.lower()
        conditions.append("LOWER(COALESCE(a.file_type, '')) = :file_type")

    term = (search or "").strip()
    if term:
        params["search"] = f"%{escape_like(term.lower())}%"
        conditions.append(
            "(LOWER(COALESCE(a.file_name, '')) LIKE :search "
            "OR LOWER(COALESCE(n.title, '')) LIKE :search "
            "OR LOWER(COALESCE(n.stock_symbol, '')) LIKE :search)"
        )
    return conditions, params


def _proxy_url(symbol: str | None, file_url: str | None) -> str | None:
    """Đường dẫn proxy PDF an toàn hiện có của API (để mở tài liệu trong tab mới)."""
    token = (symbol or "").split(",")[0].strip().upper()
    if not token or not file_url:
        return None
    return (
        f"/api/stocks/{quote(token, safe='')}/documents/pdf"
        f"?url={quote(str(file_url), safe='')}"
    )


def _serialize_document(
    row: Any, *, allowed_hosts: tuple[str, ...]
) -> dict[str, Any]:
    analysis = analyze_document_url(row["file_url"], allowed_hosts)
    issues = list(analysis["issues"])
    if row.get("news_id") is not None and row.get("news_title") is None:
        # Bản ghi đính kèm trỏ tới tin không còn tồn tại.
        issues.append("orphan_news")
    stock_symbol = row.get("stock_symbol")
    return {
        "id": int(row["id"]),
        "news_id": int(row["news_id"]) if row.get("news_id") is not None else None,
        "file_name": row["file_name"],
        "file_url": row["file_url"],
        "file_type": row["file_type"],
        "created_at": iso_datetime(row["created_at"]),
        "news_title": row.get("news_title"),
        "stock_symbol": stock_symbol,
        "published_at": iso_datetime(row.get("published_at")),
        "source": row.get("source"),
        "host": analysis["host"],
        "link_ok": not issues,
        "link_issues": issues,
        "proxy_url": (
            _proxy_url(stock_symbol, row["file_url"]) if not issues else None
        ),
    }


_DOCUMENT_SELECT = (
    "SELECT a.id, a.news_id, a.file_name, a.file_url, a.file_type, a.created_at, "
    "n.title AS news_title, n.stock_symbol, n.published_at, n.source "
    "FROM news_attachments a LEFT JOIN news n ON n.id = a.news_id "
)


def list_admin_documents(
    db: Session,
    *,
    symbol: str | None = None,
    file_type: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """Danh sách tài liệu/tệp đính kèm theo mã cổ phiếu (chỉ đọc)."""
    safe_page, safe_size = clamp_page(page, page_size)
    safe_size = min(safe_size, MAX_DOCUMENT_PAGE_SIZE)
    conditions, params = _document_filters(
        symbol=symbol, file_type=file_type, search=search
    )
    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    try:
        total = int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM news_attachments a "
                    f"LEFT JOIN news n ON n.id = a.news_id {where_sql}"
                ),
                params,
            ).scalar()
            or 0
        )
        rows = (
            db.execute(
                text(
                    _DOCUMENT_SELECT
                    + f"{where_sql} ORDER BY a.id DESC LIMIT :limit OFFSET :offset"
                ),
                {**params, "limit": safe_size, "offset": (safe_page - 1) * safe_size},
            )
            .mappings()
            .all()
        )
        file_type_rows = db.execute(
            text(
                "SELECT LOWER(COALESCE(file_type, '')) AS ft, COUNT(*) AS c "
                "FROM news_attachments GROUP BY LOWER(COALESCE(file_type, '')) "
                "ORDER BY c DESC LIMIT :limit"
            ),
            {"limit": 50},
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được danh sách tài liệu")
        raise AdminActionError(503, "Không đọc được danh sách tài liệu.")

    allowed_hosts = _allowed_hosts()
    items = [_serialize_document(row, allowed_hosts=allowed_hosts) for row in rows]
    return {
        "items": items,
        "page": safe_page,
        "page_size": safe_size,
        "total": total,
        "total_pages": total_pages(total, safe_size),
        "filters": {
            "symbol": (symbol or "").strip().upper() or None,
            "file_type": (file_type or "").strip() or None,
            "search": (search or "").strip() or None,
            "available_file_types": [
                {"value": str(row[0] or ""), "count": int(row[1])}
                for row in file_type_rows
            ],
        },
        "proxy_allowed_hosts": list(allowed_hosts),
        "issue_labels": ISSUE_LABELS,
        "link_check_note": (
            "Phân tích tĩnh URL (HTTPS, allowlist, IP literal) — không tải nội dung."
        ),
        "read_only": True,
    }


def _file_type_facets(db: Session) -> list[dict[str, Any]]:
    try:
        rows = db.execute(
            text(
                "SELECT LOWER(COALESCE(file_type, '')) AS ft, COUNT(*) AS c "
                "FROM news_attachments GROUP BY LOWER(COALESCE(file_type, '')) "
                "ORDER BY c DESC LIMIT :limit"
            ),
            {"limit": 50},
        ).all()
    except SQLAlchemyError:
        db.rollback()
        return []
    return [{"value": str(row[0] or ""), "count": int(row[1])} for row in rows]


def get_admin_documents_summary(db: Session) -> dict[str, Any]:
    """Tổng quan tài liệu: số lượng, liên kết thiếu/không an toàn, phân bố host."""
    allowed_hosts = _allowed_hosts()
    issue_counts: dict[str, int] = {}
    host_counts: dict[str, int] = {}
    with_url = 0
    missing_url = 0
    unsafe = 0
    truncated = False

    try:
        total = int(
            db.execute(text("SELECT COUNT(*) FROM news_attachments")).scalar() or 0
        )
        orphan = int(
            db.execute(
                text(
                    "SELECT COUNT(*) FROM news_attachments a "
                    "WHERE a.news_id IS NOT NULL AND NOT EXISTS "
                    "(SELECT 1 FROM news n WHERE n.id = a.news_id)"
                )
            ).scalar()
            or 0
        )
        rows = db.execute(
            text(
                "SELECT file_url FROM news_attachments ORDER BY id DESC LIMIT :limit"
            ),
            {"limit": SUMMARY_SCAN_LIMIT + 1},
        ).all()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được thống kê tài liệu")
        raise AdminActionError(503, "Không đọc được thống kê tài liệu.")

    if len(rows) > SUMMARY_SCAN_LIMIT:
        rows = rows[:SUMMARY_SCAN_LIMIT]
        truncated = True

    for row in rows:
        analysis = analyze_document_url(row[0], allowed_hosts)
        if row[0] and str(row[0]).strip():
            with_url += 1
        else:
            missing_url += 1
        if not analysis["ok"]:
            unsafe += 1
        for code in analysis["issues"]:
            issue_counts[code] = issue_counts.get(code, 0) + 1
        if analysis["host"]:
            host_counts[analysis["host"]] = host_counts.get(analysis["host"], 0) + 1

    return {
        "total": total,
        "scanned": len(rows),
        "truncated": truncated,
        "with_url": with_url,
        "missing_url": missing_url,
        "unsafe_links": unsafe,
        "orphan_attachments": orphan,
        "hosts": [
            {"value": host, "count": count}
            for host, count in sorted(host_counts.items(), key=lambda item: -item[1])
        ],
        "issues": [
            {"code": code, "label": ISSUE_LABELS.get(code, code), "count": count}
            for code, count in sorted(issue_counts.items(), key=lambda item: -item[1])
        ],
        "file_types": _file_type_facets(db),
        "proxy_allowed_hosts": list(allowed_hosts),
        "network_checked": False,
        "issue_labels": ISSUE_LABELS,
        "read_only": True,
    }


def check_document_links(
    db: Session,
    *,
    symbol: str | None = None,
    file_type: str | None = None,
    search: str | None = None,
    limit: int = 50,
    verify: bool = False,
    probe: Probe | None = None,
) -> dict[str, Any]:
    """Kiểm tra liên kết tài liệu (tĩnh + tuỳ chọn HEAD có giới hạn).

    - Danh sách URL **luôn lấy từ database**, không nhận URL từ client.
    - ``verify=True``: chỉ HEAD tối đa ``MAX_NETWORK_VERIFY`` URL đã đạt kiểm
      tra tĩnh (allowlist + HTTPS); không tải nội dung, không ghi đĩa.
    """
    safe_limit = max(1, min(MAX_LINK_CHECK_ITEMS, int(limit or 50)))
    conditions, params = _document_filters(
        symbol=symbol, file_type=file_type, search=search
    )
    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    try:
        rows = (
            db.execute(
                text(_DOCUMENT_SELECT + f"{where_sql} ORDER BY a.id DESC LIMIT :limit"),
                {**params, "limit": safe_limit},
            )
            .mappings()
            .all()
        )
    except SQLAlchemyError:
        db.rollback()
        logger.warning("Không đọc được tài liệu để kiểm tra liên kết")
        raise AdminActionError(503, "Không đọc được danh sách tài liệu.")

    allowed_hosts = _allowed_hosts()
    items = [_serialize_document(row, allowed_hosts=allowed_hosts) for row in rows]

    network_verified = 0
    for item in items:
        item["network"] = None
    if verify:
        probe_fn = probe or _default_head_probe
        for item in items:
            if network_verified >= MAX_NETWORK_VERIFY:
                break
            if not item["link_ok"]:
                continue
            result = probe_fn(item["file_url"])
            network_verified += 1
            item["network"] = {
                "checked": True,
                "reachable": bool(result.get("reachable")),
                "status_code": result.get("status_code"),
                "error": result.get("error"),
            }

    ok_count = sum(1 for item in items if item["link_ok"])
    return {
        "checked": len(items),
        "ok": ok_count,
        "unsafe": len(items) - ok_count,
        "orphan": sum(1 for item in items if "orphan_news" in item["link_issues"]),
        "items": items,
        "verify_requested": bool(verify),
        "network_verified": network_verified,
        "network_verify_limit": MAX_NETWORK_VERIFY,
        "network_note": (
            "Chỉ dùng HEAD tới URL trong database đã qua allowlist; "
            "không tải nội dung, không ghi đĩa, không follow redirect."
        ),
        "issue_labels": ISSUE_LABELS,
        "read_only": True,
    }


__all__ = [
    "ISSUE_LABELS",
    "MAX_DOCUMENT_PAGE_SIZE",
    "MAX_LINK_CHECK_ITEMS",
    "MAX_NETWORK_VERIFY",
    "SUMMARY_SCAN_LIMIT",
    "analyze_document_url",
    "check_document_links",
    "get_admin_documents_summary",
    "list_admin_documents",
]
