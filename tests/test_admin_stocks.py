"""Quản lý cổ phiếu — ADMIN03 / TASK 01 (offline SQLite in-memory).

Kiểm tra: phân quyền backend, danh sách/tìm kiếm/lọc/phân trang từ dữ liệu thật,
chi tiết doanh nghiệp, sửa thông tin cơ bản được phép, bật/tắt trạng thái (mềm,
có audit cùng transaction), không xóa cứng, không sửa trường ngoài allowlist.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select

from app.core.security import create_access_token, password_hash
from app.models.models import (
    AdminAuditLog,
    Stock,
    StockFinancial,
    StockPrice,
    StockValuation,
    User,
)
from app.services.session_service import create_session

PWD = "UserSecret123!"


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
            db, user, device_name="Test Device", user_agent="pytest", ip_address="127.0.0.1"
        )
        return create_access_token(user, session_id=int(session.id))
    finally:
        db.close()


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _insert_stock(
    factory,
    symbol: str,
    *,
    name: str | None = None,
    exchange: str = "HOSE",
    industry: str | None = "Công nghệ",
    status: str = "active",
    listed_date: date | None = None,
    website: str | None = None,
) -> int:
    db = factory()
    try:
        stock = Stock(
            symbol=symbol,
            name=name or f"Công ty {symbol}",
            exchange=exchange,
            industry=industry,
            status=status,
            listed_date=listed_date,
            website=website,
        )
        db.add(stock)
        db.commit()
        db.refresh(stock)
        return int(stock.id)
    finally:
        db.close()


def _insert_price(
    factory,
    stock_id: int,
    trading_date: date,
    *,
    close: float = 25.5,
    open_price: float | None = 25.0,
    high: float | None = 26.0,
    low: float | None = 24.5,
    volume: int = 1000,
) -> None:
    db = factory()
    try:
        db.add(
            StockPrice(
                stock_id=stock_id,
                trading_date=trading_date,
                open_price=open_price,
                high_price=high,
                low_price=low,
                close_price=close,
                adjusted_close=close,
                volume=volume,
                value_traded=close * volume * 1000,
            )
        )
        db.commit()
    finally:
        db.close()


def _insert_financial(factory, stock_id: int, period_end: date, **overrides) -> None:
    db = factory()
    try:
        payload = {
            "stock_id": stock_id,
            "period_end": period_end,
            "period_type": "year",
            "fiscal_quarter_txt": "Quý 4/2025",
            "revenue": 1_000_000.0,
            "net_profit": 200_000.0,
            "eps": 1_500.0,
            "roe": 18.5,
            "roa": 7.2,
            "source": "CAFEF",
        }
        payload.update(overrides)
        db.add(StockFinancial(**payload))
        db.commit()
    finally:
        db.close()


def _insert_valuation(factory, stock_id: int, valuation_date: date, **overrides) -> None:
    db = factory()
    try:
        payload = {
            "stock_id": stock_id,
            "valuation_date": valuation_date,
            "period_type": "year",
            "fiscal_quarter_txt": "Quý 4/2025",
            "market_cap": 50_000.0,
            "pe": 15.5,
            "pb": 2.4,
            "ps": 1.8,
            "source": "CAFEF",
        }
        payload.update(overrides)
        db.add(StockValuation(**payload))
        db.commit()
    finally:
        db.close()


def _audit_rows(factory) -> list[AdminAuditLog]:
    db = factory()
    try:
        return list(db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id)).all())
    finally:
        db.close()


def _seed_stocks(factory) -> dict[str, int]:
    return {
        "mwg": _insert_stock(factory, "MWG", name="Thế Giới Di Động", industry="Bán lẻ"),
        "fpt": _insert_stock(factory, "FPT", name="Công ty CP FPT", industry="Công nghệ"),
        "pvs": _insert_stock(
            factory, "PVS", name="Dầu khí PVS", exchange="HNX", industry="Dầu khí"
        ),
        "old": _insert_stock(
            factory,
            "OLD",
            name="Mã đã ngừng",
            exchange="UPCOM",
            industry="Khác",
            status="inactive",
        ),
    }


# --------------------------------------------------------------- phân quyền
ADMIN02_ENDPOINTS = [
    ("get", "/api/admin/stocks", {}),
    ("get", "/api/admin/stocks/facets", {}),
    ("get", "/api/admin/stocks/1", {}),
    ("patch", "/api/admin/stocks/1", {"json": {"name": "Hacked"}}),
    ("post", "/api/admin/stocks/1/status", {"json": {"active": False}}),
    ("get", "/api/admin/market-data/overview", {}),
    ("get", "/api/admin/market-data/symbols", {}),
    ("get", "/api/admin/market-data/MWG/history", {}),
    ("get", "/api/admin/financials/overview", {}),
    ("get", "/api/admin/financials/MWG", {}),
    ("get", "/api/admin/data-quality/summary", {}),
    ("get", "/api/admin/data-quality/stocks", {}),
]


def test_admin_data_endpoints_require_authentication(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_anon", role="admin")
    for method, path, kwargs in ADMIN02_ENDPOINTS:
        response = getattr(client, method)(path, **kwargs)
        assert response.status_code == 401, f"{method.upper()} {path}: {response.status_code}"


def test_admin_data_endpoints_forbid_normal_user(api_client):
    client, factory = api_client
    _insert_user(factory, "plain_user", role="user")
    headers = _auth(_token_for(factory, "plain_user"))
    for method, path, kwargs in ADMIN02_ENDPOINTS:
        response = getattr(client, method)(path, headers=headers, **kwargs)
        assert response.status_code == 403, f"{method.upper()} {path}: {response.status_code}"
        body = response.text
        assert "items" not in body and "stock" not in body.lower()


# ---------------------------------------------------------- danh sách cổ phiếu
def test_admin_list_stocks_returns_real_data_with_search_filters_and_paging(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_list", role="admin")
    _seed_stocks(factory)
    headers = _auth(_token_for(factory, "adm_list"))

    response = client.get("/api/admin/stocks?sort_by=symbol&sort_order=asc", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 4
    assert [item["symbol"] for item in body["items"]] == ["FPT", "MWG", "OLD", "PVS"]
    assert body["page"] == 1 and body["page_size"] == 20 and body["total_pages"] == 1
    assert set(body["items"][0]) == {
        "id",
        "symbol",
        "name",
        "exchange",
        "industry",
        "company_type",
        "status",
        "listed_date",
        "website",
        "reference_price",
        "current_price",
        "change_percent",
        "created_at",
        "updated_at",
    }

    by_symbol = client.get("/api/admin/stocks?search=mw", headers=headers).json()
    assert [item["symbol"] for item in by_symbol["items"]] == ["MWG"]

    by_name = client.get("/api/admin/stocks?search=FPT", headers=headers).json()
    assert [item["symbol"] for item in by_name["items"]] == ["FPT"]

    by_industry = client.get(
        "/api/admin/stocks?search=D%E1%BA%A7u%20kh%C3%AD", headers=headers
    ).json()
    assert [item["symbol"] for item in by_industry["items"]] == ["PVS"]

    hnx = client.get("/api/admin/stocks?exchange=HNX", headers=headers).json()
    assert [item["symbol"] for item in hnx["items"]] == ["PVS"]

    upcom_inactive = client.get(
        "/api/admin/stocks?exchange=UPCOM&status=inactive", headers=headers
    ).json()
    assert [item["symbol"] for item in upcom_inactive["items"]] == ["OLD"]

    industry = client.get(
        "/api/admin/stocks?industry=C%C3%B4ng%20ngh%E1%BB%87", headers=headers
    ).json()
    assert [item["symbol"] for item in industry["items"]] == ["FPT"]

    page1 = client.get(
        "/api/admin/stocks?page=1&page_size=2&sort_by=symbol&sort_order=asc", headers=headers
    ).json()
    page2 = client.get(
        "/api/admin/stocks?page=2&page_size=2&sort_by=symbol&sort_order=asc", headers=headers
    ).json()
    assert [item["symbol"] for item in page1["items"]] == ["FPT", "MWG"]
    assert [item["symbol"] for item in page2["items"]] == ["OLD", "PVS"]
    assert page1["total_pages"] == 2

    bad_exchange = client.get("/api/admin/stocks?exchange=XYZ", headers=headers)
    assert bad_exchange.status_code == 422


def test_admin_stock_facets_reflect_real_data(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_facets", role="admin")
    _seed_stocks(factory)
    headers = _auth(_token_for(factory, "adm_facets"))

    response = client.get("/api/admin/stocks/facets", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    exchanges = {item["value"]: item["count"] for item in body["exchanges"]}
    assert exchanges == {"HNX": 1, "HOSE": 2, "UPCOM": 1}
    industries = {item["value"]: item["count"] for item in body["industries"]}
    assert industries["Bán lẻ"] == 1 and industries["Công nghệ"] == 1
    statuses = {item["value"]: item["count"] for item in body["statuses"]}
    assert statuses == {"active": 3, "inactive": 1}


# --------------------------------------------------------------- chi tiết mã
def test_admin_stock_detail_includes_company_fields_and_coverage(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_detail", role="admin")
    ids = _seed_stocks(factory)
    fpt_id = ids["fpt"]
    today = _utcnow().date()
    _insert_price(factory, fpt_id, today - timedelta(days=2), close=30.0)
    _insert_price(factory, fpt_id, today - timedelta(days=1), close=31.0)
    _insert_financial(factory, fpt_id, date(2025, 12, 31))
    _insert_valuation(factory, fpt_id, date(2025, 12, 31))
    headers = _auth(_token_for(factory, "adm_detail"))

    response = client.get(f"/api/admin/stocks/{fpt_id}", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["symbol"] == "FPT"
    assert "url_logo" in body and "description" in body and "icb_name1" in body
    coverage = body["coverage"]
    assert coverage["price_records"] == 2
    assert coverage["latest_trading_date"] == (today - timedelta(days=1)).isoformat()
    assert coverage["financial_periods"] == 1
    assert coverage["latest_financial_period"] == "2025-12-31"
    assert coverage["valuation_records"] == 1
    assert coverage["financial_metric_records"] == 0

    missing = client.get("/api/admin/stocks/999999", headers=headers)
    assert missing.status_code == 404


# ------------------------------------------------------------------ sửa mã
def test_admin_update_stock_updates_allowed_fields_and_audits(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_update", role="admin")
    ids = _seed_stocks(factory)
    fpt_id = ids["fpt"]
    headers = _auth(_token_for(factory, "adm_update"))

    response = client.patch(
        f"/api/admin/stocks/{fpt_id}",
        json={
            "name": "Công ty Cổ phần FPT (cập nhật)",
            "industry": "Công nghệ thông tin",
            "company_type": "CTCP",
            "listed_date": "2006-12-13",
            "website": "https://fpt.com.vn",
            "description": "Tập đoàn công nghệ",
            # Trường ngoài allowlist — phải bị bỏ qua
            "symbol": "HACK",
            "exchange": "UPCOM",
            "status": "inactive",
            "current_price": 999999,
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] is True
    assert sorted(body["changed_fields"]) == [
        "company_type",
        "description",
        "industry",
        "listed_date",
        "name",
        "website",
    ]
    stock = body["stock"]
    assert stock["symbol"] == "FPT"
    assert stock["exchange"] == "HOSE"
    assert stock["status"] == "active"
    assert stock["listed_date"] == "2006-12-13"
    assert stock["website"] == "https://fpt.com.vn"

    rows = _audit_rows(factory)
    assert len(rows) == 1
    assert rows[0].action == "stock.update"
    assert rows[0].target_username == "FPT"
    assert rows[0].admin_username == "adm_update"
    assert "Công ty Cổ phần FPT" in (rows[0].details or "")

    # Gửi lại đúng dữ liệu hiện tại ⇒ không thay đổi, không ghi thêm audit.
    same = client.patch(
        f"/api/admin/stocks/{fpt_id}",
        json={"name": "Công ty Cổ phần FPT (cập nhật)"},
        headers=headers,
    )
    assert same.status_code == 200
    assert same.json()["changed"] is False
    assert len(_audit_rows(factory)) == 1


def test_admin_update_stock_validates_input(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_validate", role="admin")
    ids = _seed_stocks(factory)
    headers = _auth(_token_for(factory, "adm_validate"))

    empty_name = client.patch(
        f"/api/admin/stocks/{ids['mwg']}", json={"name": "   "}, headers=headers
    )
    assert empty_name.status_code == 400

    bad_website = client.patch(
        f"/api/admin/stocks/{ids['mwg']}",
        json={"website": "javascript:alert(1)"},
        headers=headers,
    )
    assert bad_website.status_code == 400
    assert "Website" in bad_website.json()["detail"]

    bad_date = client.patch(
        f"/api/admin/stocks/{ids['mwg']}",
        json={"listed_date": "13-12-2006"},
        headers=headers,
    )
    assert bad_date.status_code == 422

    missing = client.patch(
        "/api/admin/stocks/999999", json={"name": "Không tồn tại"}, headers=headers
    )
    assert missing.status_code == 404

    # Không có bản ghi audit nào cho các yêu cầu lỗi.
    assert _audit_rows(factory) == []


def test_admin_update_stock_rolls_back_when_audit_fails(api_client, monkeypatch):
    from app.services import admin_catalog
    from app.services.admin_audit import AuditLogError

    client, factory = api_client
    _insert_user(factory, "adm_audit_fail", role="admin")
    ids = _seed_stocks(factory)
    headers = _auth(_token_for(factory, "adm_audit_fail"))

    def _boom(*_args, **_kwargs):
        raise AuditLogError("audit bắt buộc thất bại (test)")

    monkeypatch.setattr(admin_catalog, "record_admin_audit", _boom)
    response = client.patch(
        f"/api/admin/stocks/{ids['mwg']}",
        json={"name": "Tên Không Được Lưu"},
        headers=headers,
    )
    assert response.status_code == 503, response.text

    db = factory()
    try:
        stock = db.get(Stock, ids["mwg"])
        assert stock is not None
        assert stock.name == "Thế Giới Di Động"
    finally:
        db.close()
    assert _audit_rows(factory) == []


# ------------------------------------------------- kích hoạt / vô hiệu hóa
def test_admin_deactivate_and_activate_stock_is_soft_and_audited(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_status", role="admin")
    ids = _seed_stocks(factory)
    mwg_id = ids["mwg"]
    today = _utcnow().date()
    _insert_price(factory, mwg_id, today - timedelta(days=1))
    headers = _auth(_token_for(factory, "adm_status"))

    deactivate = client.post(
        f"/api/admin/stocks/{mwg_id}/status", json={"active": False}, headers=headers
    )
    assert deactivate.status_code == 200, deactivate.text
    body = deactivate.json()
    assert body["changed"] is True
    assert body["action"] == "stock.deactivate"
    assert body["status"] == "inactive"
    assert body["stock"]["status"] == "inactive"

    # Idempotent: gọi lại ⇒ changed=False, không ghi audit thêm.
    again = client.post(
        f"/api/admin/stocks/{mwg_id}/status", json={"active": False}, headers=headers
    )
    assert again.status_code == 200
    assert again.json()["changed"] is False
    assert [row.action for row in _audit_rows(factory)] == ["stock.deactivate"]

    # Dữ liệu liên quan KHÔNG bị xóa khi vô hiệu hóa.
    db = factory()
    try:
        prices = int(
            db.scalar(
                select(func.count(StockPrice.id)).where(StockPrice.stock_id == mwg_id)
            )
            or 0
        )
        assert prices == 1
        assert db.get(Stock, mwg_id) is not None
    finally:
        db.close()

    activate = client.post(
        f"/api/admin/stocks/{mwg_id}/status", json={"active": True}, headers=headers
    )
    assert activate.status_code == 200
    assert activate.json()["status"] == "active"
    assert activate.json()["action"] == "stock.activate"
    assert [row.action for row in _audit_rows(factory)] == [
        "stock.deactivate",
        "stock.activate",
    ]

    missing = client.post(
        "/api/admin/stocks/999999/status", json={"active": False}, headers=headers
    )
    assert missing.status_code == 404


def test_admin_cannot_hard_delete_stock(api_client):
    client, factory = api_client
    _insert_user(factory, "adm_delete", role="admin")
    ids = _seed_stocks(factory)
    headers = _auth(_token_for(factory, "adm_delete"))

    response = client.delete(f"/api/admin/stocks/{ids['mwg']}", headers=headers)
    assert response.status_code == 405

    db = factory()
    try:
        assert db.get(Stock, ids["mwg"]) is not None
    finally:
        db.close()
