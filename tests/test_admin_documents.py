"""Quản lý tài liệu & kiểm tra liên kết — ADMIN04 / TASK 02 (offline SQLite).

Kiểm tra: phân tích URL tĩnh (không gọi mạng), danh sách tài liệu theo mã cổ
phiếu, thống kê, kiểm tra liên kết lỗi + chặn URL không an toàn; HEAD chỉ chạy
khi bật ``verify`` và chỉ tới URL trong DB đã qua allowlist (inject probe).
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select, text

from app.core.security import create_access_token, password_hash
from app.models.models import User
from app.services.admin_documents import analyze_document_url
from app.services.session_service import create_session

PWD = "UserSecret123!"
ALLOWED = ("cafef.vn", "www.cafef.vn")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _insert_user(factory, username: str, *, role: str = "user") -> int:
    db = factory()
    try:
        user = User(
            username=username,
            email=f"{username}@example.com",
            password_hash=password_hash.hash(PWD),
            full_name=username,
            role=role,
            is_active=True,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return int(user.id)
    finally:
        db.close()


def _token_for(factory, username: str) -> str:
    db = factory()
    try:
        user = db.scalar(select(User).where(User.username == username))
        assert user is not None
        session, _raw = create_session(
            db,
            user,
            device_name="Test Device",
            user_agent="pytest",
            ip_address="127.0.0.1",
        )
        return create_access_token(user, session_id=int(session.id))
    finally:
        db.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _insert_news(factory, *, title: str, stock_symbol: str) -> int:
    now = _utcnow()
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO news (stock_symbol, title, source, source_url, "
                "source_url_hash, published_at, created_at, updated_at) "
                "VALUES (:symbol, :title, 'CafeF', :url, :hash, :now, :now, :now)"
            ),
            {
                "symbol": stock_symbol,
                "title": title,
                "url": f"https://cafef.vn/{abs(hash(title))}.chn",
                "hash": f"hash-{abs(hash(title))}",
                "now": now,
            },
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def _insert_attachment(
    factory,
    news_id: int,
    *,
    file_name: str,
    file_url: str | None,
    file_type: str = "pdf",
) -> int:
    db = factory()
    try:
        result = db.execute(
            text(
                "INSERT INTO news_attachments (news_id, file_name, file_url, file_type) "
                "VALUES (:news_id, :file_name, :file_url, :file_type)"
            ),
            {
                "news_id": news_id,
                "file_name": file_name,
                "file_url": file_url,
                "file_type": file_type,
            },
        )
        db.commit()
        return int(result.lastrowid)
    finally:
        db.close()


def test_analyze_document_url_static_checks():
    ok = analyze_document_url(
        "https://cafef.vn/du-lieu/BCTC-FPT-2025.pdf", ALLOWED
    )
    assert ok == {"ok": True, "issues": [], "host": "cafef.vn"}

    missing = analyze_document_url("", ALLOWED)
    assert missing["issues"] == ["missing_url"]

    http = analyze_document_url("http://cafef.vn/a.pdf", ALLOWED)
    assert "not_https" in http["issues"]

    other_host = analyze_document_url("https://evil.example/a.pdf", ALLOWED)
    assert "host_not_allowed" in other_host["issues"]

    credentials = analyze_document_url("https://user:pass@cafef.vn/a.pdf", ALLOWED)
    assert "credentials_in_url" in credentials["issues"]

    ip_literal = analyze_document_url("https://127.0.0.1/a.pdf", ALLOWED)
    assert "ip_literal" in ip_literal["issues"]
    assert "host_not_allowed" in ip_literal["issues"]

    port = analyze_document_url("https://cafef.vn:8443/a.pdf", ALLOWED)
    assert "port_not_allowed" in port["issues"]

    javascript = analyze_document_url("javascript:alert(1)", ALLOWED)
    assert "not_https" in javascript["issues"]

    too_long = analyze_document_url(
        "https://cafef.vn/" + "a" * 5000, ALLOWED
    )
    assert "too_long" in too_long["issues"]


def _seed_documents(factory) -> dict[str, int]:
    fpt = _insert_news(factory, title="FPT công bố BCTC", stock_symbol="FPT")
    multi = _insert_news(factory, title="Tin chung", stock_symbol="FPT,MWG")
    ids = {
        "fpt_news": fpt,
        "multi_news": multi,
        "valid": _insert_attachment(
            factory,
            fpt,
            file_name="BCTC-FPT-2025.pdf",
            file_url="https://cafef.vn/du-lieu/BCTC-FPT-2025.pdf",
        ),
        "valid_multi": _insert_attachment(
            factory,
            multi,
            file_name="BCTC-MWG-2025.pdf",
            file_url="https://www.cafef.vn/du-lieu/BCTC-MWG-2025.pdf",
        ),
        "unsafe_host": _insert_attachment(
            factory,
            fpt,
            file_name="tai-lieu-la.pdf",
            file_url="https://evil.example/tai-lieu.pdf",
        ),
        "missing_url": _insert_attachment(
            factory, fpt, file_name="khong-co-url.pdf", file_url=None
        ),
        "orphan": _insert_attachment(
            factory,
            999999,
            file_name="mo-coi.pdf",
            file_url="https://cafef.vn/du-lieu/mo-coi.pdf",
        ),
        "xlsx": _insert_attachment(
            factory,
            fpt,
            file_name="bang-tinh.xlsx",
            file_url="https://cafef.vn/du-lieu/bang-tinh.xlsx",
            file_type="xlsx",
        ),
    }
    return ids


DOCUMENT_ENDPOINTS = [
    ("get", "/api/admin/documents", {}),
    ("get", "/api/admin/documents/summary", {}),
    ("get", "/api/admin/documents/link-check", {}),
]


def test_admin_document_endpoints_require_admin(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_docs_anon", role="admin")
    for method, path, kwargs in DOCUMENT_ENDPOINTS:
        assert getattr(client, method)(path, **kwargs).status_code == 401

    _insert_user(factory, "plain_docs_user", role="user")
    headers = _auth(_token_for(factory, "plain_docs_user"))
    for method, path, kwargs in DOCUMENT_ENDPOINTS:
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 403, f"{method.upper()} {path}"
        assert "items" not in response.text


def test_admin_list_documents_by_symbol_filters_and_paging(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_docs_list", role="admin")
    ids = _seed_documents(factory)
    headers = _auth(_token_for(factory, "adm_docs_list"))

    all_docs = client.get("/api/admin/documents", headers=headers)
    assert all_docs.status_code == 200, all_docs.text
    body = all_docs.json()
    assert body["total"] == 6
    assert body["read_only"] is True
    assert "cafef.vn" in body["proxy_allowed_hosts"]
    types = {
        row["value"]: row["count"] for row in body["filters"]["available_file_types"]
    }
    assert types["pdf"] == 5 and types["xlsx"] == 1

    # Lọc theo mã FPT ⇒ gồm cả tin gắn nhiều mã "FPT,MWG".
    fpt = client.get("/api/admin/documents?symbol=FPT", headers=headers).json()
    assert fpt["total"] == 5
    assert {row["id"] for row in fpt["items"]} >= {ids["valid"], ids["valid_multi"]}

    mwg = client.get("/api/admin/documents?symbol=MWG", headers=headers).json()
    assert [row["id"] for row in mwg["items"]] == [ids["valid_multi"]]

    pdf_only = client.get("/api/admin/documents?file_type=pdf", headers=headers).json()
    assert pdf_only["total"] == 5

    searched = client.get(
        "/api/admin/documents?search=BCTC-MWG", headers=headers
    ).json()
    assert [row["id"] for row in searched["items"]] == [ids["valid_multi"]]

    page1 = client.get(
        "/api/admin/documents?page=1&page_size=2", headers=headers
    ).json()
    page2 = client.get(
        "/api/admin/documents?page=2&page_size=2", headers=headers
    ).json()
    assert page1["total_pages"] == 3
    assert [row["id"] for row in page1["items"]] != [
        row["id"] for row in page2["items"]
    ]

    # Đánh giá liên kết tĩnh trên từng tài liệu.
    by_id = {row["id"]: row for row in body["items"]}
    assert by_id[ids["valid"]]["link_ok"] is True
    assert by_id[ids["valid"]]["link_issues"] == []
    assert by_id[ids["valid"]]["proxy_url"].startswith(
        "/api/stocks/FPT/documents/pdf?url="
    )
    assert by_id[ids["unsafe_host"]]["link_ok"] is False
    assert "host_not_allowed" in by_id[ids["unsafe_host"]]["link_issues"]
    assert by_id[ids["unsafe_host"]]["proxy_url"] is None
    assert "missing_url" in by_id[ids["missing_url"]]["link_issues"]
    assert "orphan_news" in by_id[ids["orphan"]]["link_issues"]


def test_admin_documents_summary_counts_broken_and_unsafe_links(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_docs_summary", role="admin")
    _seed_documents(factory)
    headers = _auth(_token_for(factory, "adm_docs_summary"))

    body = client.get("/api/admin/documents/summary", headers=headers).json()
    assert body["total"] == 6
    assert body["with_url"] == 5
    assert body["missing_url"] == 1
    # Không an toàn/không hợp lệ: host ngoài allowlist + thiếu URL.
    assert body["unsafe_links"] == 2
    assert body["orphan_attachments"] == 1
    assert body["network_checked"] is False
    assert body["read_only"] is True
    hosts = {row["value"]: row["count"] for row in body["hosts"]}
    assert hosts == {"cafef.vn": 3, "www.cafef.vn": 1, "evil.example": 1}
    issues = {row["code"] for row in body["issues"]}
    assert {"host_not_allowed", "missing_url"} <= issues


def test_admin_documents_link_check_static_and_limited_head(api_client, monkeypatch):
    from app.services import admin_documents

    client, factory = api_client
    _insert_user(factory, "adm_docs_check", role="admin")
    ids = _seed_documents(factory)
    headers = _auth(_token_for(factory, "adm_docs_check"))

    calls: list[str] = []

    def _fake_probe(url: str):
        calls.append(url)
        return {"reachable": True, "status_code": 200, "error": None}

    monkeypatch.setattr(admin_documents, "_default_head_probe", _fake_probe)

    # Mặc định: chỉ phân tích tĩnh — KHÔNG gọi mạng.
    static = client.get("/api/admin/documents/link-check", headers=headers).json()
    assert static["checked"] == 6
    assert static["ok"] == 3
    assert static["unsafe"] == 3
    assert static["orphan"] == 1
    assert static["network_verified"] == 0
    assert static["verify_requested"] is False
    assert calls == []
    assert all(item["network"] is None for item in static["items"])

    # verify=true ⇒ chỉ HEAD URL đã đạt kiểm tra tĩnh, tối đa 10 URL.
    verified = client.get(
        "/api/admin/documents/link-check?verify=true&limit=50", headers=headers
    ).json()
    assert verified["verify_requested"] is True
    assert verified["network_verified"] == 3
    assert verified["network_verify_limit"] == 10
    assert len(calls) == 3
    assert all(
        url.startswith("https://cafef.vn") or url.startswith("https://www.cafef.vn")
        for url in calls
    )
    assert all("evil.example" not in url for url in calls)
    reachable = {item["id"] for item in verified["items"] if item["network"]}
    assert reachable == {ids["valid"], ids["valid_multi"], ids["xlsx"]}

    # Lọc theo mã ⇒ chỉ kiểm tra tài liệu của mã đó.
    scoped = client.get(
        "/api/admin/documents/link-check?symbol=MWG", headers=headers
    ).json()
    assert scoped["checked"] == 1
    assert scoped["items"][0]["id"] == ids["valid_multi"]
