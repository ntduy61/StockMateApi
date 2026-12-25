"""Kiểm thử xử lý lỗi tập trung + hợp đồng API (Phase 02C — Task 07/08).

Chạy trên SQLite in-memory (không cần MariaDB):
- Header ``X-Request-ID`` (sinh mới/echo lại).
- Validation error 422 **không** echo giá trị người dùng gửi.
- ``HTTPException`` giữ ``detail`` + header (429 Retry-After, 401 WWW-Authenticate).
- Lỗi DB/exception không lộ SQL, traceback, đường dẫn, credential.
- ``get_stocks``: COUNT khớp bộ lọc ``q`` + phân trang; chặn ``page_size`` quá lớn.
- ``report_sumary`` lỗi nội bộ ⇒ 500 generic (không 200 kèm lỗi, không lộ SQL).
- ``financial_indicators`` mã không tồn tại ⇒ 404; lỗi hệ thống ⇒ 500 generic.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.db.database import get_db
from app.main import app


@pytest.fixture()
def client(api_client):
    test_client, factory = api_client
    yield test_client, factory


@pytest.fixture()
def seeded_stocks(client):
    test_client, factory = client
    db = factory()
    try:
        for symbol, name, exchange in (
            ("AAA", "Alpha Corp", "HOSE"),
            ("AAB", "Beta Corp", "HOSE"),
            ("BBB", "Gamma Corp", "HNX"),
            ("CCC", "Delta Corp", "UPCOM"),
        ):
            db.execute(
                text(
                    "INSERT INTO stocks (symbol, name, exchange, current_price) "
                    "VALUES (:s, :n, :e, 10.0)"
                ),
                {"s": symbol, "n": name, "e": exchange},
            )
        db.commit()
    finally:
        db.close()
    return test_client


# --------------------------------------------------------------- request id
def test_request_id_is_returned(client):
    test_client, _ = client
    response = test_client.get("/api/health")
    assert response.status_code == 200
    assert response.headers.get("X-Request-ID")


def test_request_id_is_echoed_when_provided(client):
    test_client, _ = client
    response = test_client.get(
        "/api/health", headers={"X-Request-ID": "req-from-client-123"}
    )
    assert response.headers["X-Request-ID"] == "req-from-client-123"


def test_request_id_generated_when_header_invalid(client):
    test_client, _ = client
    response = test_client.get(
        "/api/health", headers={"X-Request-ID": "x" * 200}
    )
    request_id = response.headers["X-Request-ID"]
    assert request_id != "x" * 200
    assert len(request_id) == 32


# ------------------------------------------------------------------ 422
def test_validation_error_does_not_echo_input_value(client):
    test_client, _ = client
    secret = "my-Secret-Password-999"
    response = test_client.post(
        "/api/auth/register",
        json={
            "username": "ab",  # quá ngắn
            "email": "not-an-email",
            "password": secret,
        },
    )
    assert response.status_code == 422
    payload = response.json()
    assert isinstance(payload["detail"], list)
    assert all("input" not in item for item in payload["detail"])
    assert secret not in response.text
    assert response.headers.get("X-Request-ID")


def test_invalid_json_body_returns_422(client):
    test_client, _ = client
    response = test_client.post(
        "/api/auth/login",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert "Traceback" not in response.text


# --------------------------------------------------------- HTTPException
def test_unknown_endpoint_returns_404_with_detail(client):
    test_client, _ = client
    response = test_client.get("/api/does-not-exist")
    assert response.status_code == 404
    assert "detail" in response.json()


def test_authentication_required_returns_401_with_www_authenticate(client):
    test_client, _ = client
    response = test_client.get("/api/auth/me")
    assert response.status_code == 401
    assert response.headers.get("WWW-Authenticate") == "Bearer"


# ------------------------------------------------------------- DB errors
class _BrokenSession:
    """Session giả lập lỗi mất kết nối DB."""

    def scalar(self, *args, **kwargs):  # noqa: ARG002
        raise OperationalError("SELECT 1", {}, Exception("Connection refused"))

    def execute(self, *args, **kwargs):  # noqa: ARG002
        raise OperationalError("SELECT 1", {}, Exception("Connection refused"))

    def scalars(self, *args, **kwargs):  # noqa: ARG002
        raise OperationalError("SELECT 1", {}, Exception("Connection refused"))


def test_database_outage_returns_503_without_internal_details():
    app.dependency_overrides[get_db] = lambda: _BrokenSession()
    try:
        with TestClient(app, raise_server_exceptions=False) as test_client:
            response = test_client.get("/api/stocks")
        assert response.status_code == 503
        body = response.text
        assert "Connection refused" not in body
        assert "SELECT" not in body
        assert "3306" not in body
        assert "detail" in response.json()
    finally:
        app.dependency_overrides.clear()


class _ExplodingEndpointSession:
    def scalar(self, *args, **kwargs):  # noqa: ARG002
        raise RuntimeError("secret internal detail: /srv/app/db.py line 42")


def test_unhandled_exception_returns_500_generic():
    app.dependency_overrides[get_db] = lambda: _ExplodingEndpointSession()
    try:
        with TestClient(app, raise_server_exceptions=False) as test_client:
            response = test_client.get("/api/stocks")
        assert response.status_code == 500
        body = response.text
        assert "secret internal detail" not in body
        assert "/srv/app" not in body
        assert "RuntimeError" not in body
    finally:
        app.dependency_overrides.clear()



# ---------------------------------------------------------- get_stocks
def test_get_stocks_total_matches_query(seeded_stocks):
    response = seeded_stocks.get("/api/stocks")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 4
    assert len(body["items"]) == 4


def test_get_stocks_total_applies_q_filter(seeded_stocks):
    response = seeded_stocks.get("/api/stocks", params={"q": "AA"})
    body = response.json()
    assert response.status_code == 200
    assert body["total"] == 2
    assert {item["symbol"] for item in body["items"]} == {"AAA", "AAB"}


def test_get_stocks_total_applies_exchange_and_q(seeded_stocks):
    response = seeded_stocks.get(
        "/api/stocks", params={"exchange": "hose", "q": "AA"}
    )
    body = response.json()
    assert body["total"] == 2

    response = seeded_stocks.get(
        "/api/stocks", params={"exchange": "hnx", "q": "AA"}
    )
    assert response.json()["total"] == 0


def test_get_stocks_pagination_total_is_consistent(seeded_stocks):
    response = seeded_stocks.get(
        "/api/stocks", params={"page": 2, "page_size": 2}
    )
    body = response.json()
    assert body["total"] == 4
    assert len(body["items"]) == 2
    assert body["page"] == 2
    assert body["page_size"] == 2


def test_get_stocks_like_wildcards_are_escaped(seeded_stocks):
    for keyword in ("%", "_", "' OR 1=1 --"):
        response = seeded_stocks.get("/api/stocks", params={"q": keyword})
        assert response.status_code == 200, keyword
        assert response.json()["total"] == 0, keyword


def test_get_stocks_rejects_invalid_pagination(seeded_stocks):
    assert seeded_stocks.get("/api/stocks", params={"page": 0}).status_code == 422
    assert (
        seeded_stocks.get("/api/stocks", params={"page_size": 101}).status_code
        == 422
    )
    long_q = "a" * 101
    assert (
        seeded_stocks.get("/api/stocks", params={"q": long_q}).status_code == 422
    )


def test_get_stocks_empty_result_shape(seeded_stocks):
    response = seeded_stocks.get("/api/stocks", params={"q": "ZZZZ"})
    body = response.json()
    assert body["total"] == 0
    assert body["items"] == []


# ------------------------------------------------------- report_sumary
def test_report_sumary_internal_error_returns_500_not_200(seeded_stocks):
    response = seeded_stocks.get("/api/stocks/AAA/report_sumary")
    assert response.status_code == 500
    body = response.json()
    assert "detail" in body
    text_body = response.text
    assert "no such table" not in text_body.lower()
    assert "financial_report_raw_cache" not in text_body
    assert "error" not in body  # không còn dạng {data: [], error: "..."}


def test_report_sumary_rejects_invalid_page_size(seeded_stocks):
    response = seeded_stocks.get(
        "/api/stocks/AAA/report_sumary", params={"pageSize": 1000}
    )
    assert response.status_code == 422


# --------------------------------------------------- financial_indicators
def test_financial_indicators_unknown_symbol_returns_404(seeded_stocks):
    response = seeded_stocks.get("/api/stocks/ZZZ/financial_indicators")
    assert response.status_code == 404
    assert response.json()["detail"] == "Không tìm thấy cổ phiếu"


def test_financial_indicators_internal_error_returns_500_generic(seeded_stocks, client):
    # Bảng `stockmate.financial_metric_definitions` không có trên SQLite ⇒ lỗi hệ thống.
    # Từ ADMIN03 `tests/db_factory.py` đã tạo bảng này ⇒ xoá ngay trong test để tái hiện
    # đúng kịch bản "thiếu bảng" (không đổi hành vi endpoint).
    _, factory = client
    db = factory()
    try:
        db.execute(text("DROP TABLE financial_metric_definitions"))
        db.commit()
    finally:
        db.close()
    response = seeded_stocks.get("/api/stocks/AAA/financial_indicators")
    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Không thể lấy dữ liệu chỉ tiêu tài chính"
    assert "sqlite" not in response.text.lower()
    assert "no such table" not in response.text.lower()
