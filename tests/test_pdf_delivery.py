"""Unit + route test cho phân phối PDF an toàn (Phase 02B — Task 10)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import db_factory  # noqa: F401  (đảm bảo sys.path có tests/)
from app.api.v1.endpoints import stocks
from app.core import pdf_delivery
from app.core.pdf_proxy import PdfProxyError


class FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False

    def iter_chunks(self):
        yield from self._chunks

    def close(self):
        self.closed = True


# --------------------------------------------------------------- spool_stream
def test_spool_stream_success_and_iter_deletes_file(tmp_path):
    stream = FakeStream([b"%PDF-1.4 ", b"body", b"more"])
    expected = b"%PDF-1.4 " + b"body" + b"more"
    path, size = pdf_delivery.spool_stream(stream, max_bytes=1024, total_timeout=30)
    try:
        assert size == len(expected)
        with open(path, "rb") as handle:
            assert handle.read() == expected
    finally:
        pdf_delivery._safe_remove(path)

    # iter_temp_file đọc xong thì xóa file.
    path2, _ = pdf_delivery.spool_stream(
        FakeStream([b"%PDF-abc"]), max_bytes=1024, total_timeout=30
    )
    content = b"".join(pdf_delivery.iter_temp_file(path2))
    assert content == b"%PDF-abc"
    import os

    assert not os.path.exists(path2)


def test_spool_stream_oversize_raises_413_and_removes_file(tmp_path, monkeypatch):
    import tempfile as _tempfile

    created = {}
    real_mkstemp = _tempfile.mkstemp

    def fake_mkstemp(prefix="", suffix=""):
        fd, path = real_mkstemp(dir=tmp_path, prefix=prefix, suffix=suffix)
        created["path"] = path
        return fd, path

    monkeypatch.setattr(pdf_delivery.tempfile, "mkstemp", fake_mkstemp)

    stream = FakeStream([b"%PDF-", b"X" * 100])
    with pytest.raises(PdfProxyError) as exc:
        pdf_delivery.spool_stream(stream, max_bytes=16, total_timeout=30)
    assert exc.value.status_code == 413

    import os

    assert not os.path.exists(created["path"])


def test_spool_stream_timeout_raises_504(monkeypatch):
    clock = [0.0]

    def fake_monotonic():
        clock[0] += 100
        return clock[0]

    monkeypatch.setattr(pdf_delivery.time, "monotonic", fake_monotonic)

    stream = FakeStream([b"%PDF-", b"a", b"b"])
    with pytest.raises(PdfProxyError) as exc:
        pdf_delivery.spool_stream(stream, max_bytes=1024, total_timeout=50)
    assert exc.value.status_code == 504


# ----------------------------------------------------------- concurrency limit
def test_concurrency_limiter_capacity():
    limiter = pdf_delivery.PdfConcurrencyLimiter(capacity=2)
    assert limiter.try_acquire() is True
    assert limiter.try_acquire() is True
    assert limiter.try_acquire() is False
    limiter.release()
    assert limiter.try_acquire() is True


# ------------------------------------------------------------------ route level
PDF_ROUTE = "/api/stocks/AAA/v2/documents/pdf"
PDF_URL = "https://cafef.vn/a.pdf"


def _fake_settings(**overrides):
    base = dict(
        PDF_PROXY_MAX_BYTES=1024,
        PDF_PROXY_TOTAL_TIMEOUT=30.0,
        PDF_PROXY_RATE_LIMIT_PER_MINUTE=30,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_route_returns_413_when_stream_too_large(api_client, monkeypatch):
    client, _ = api_client
    monkeypatch.setattr(stocks, "get_settings", lambda: _fake_settings(PDF_PROXY_MAX_BYTES=16))
    monkeypatch.setattr(
        stocks, "open_pdf_stream", lambda url, **kw: FakeStream([b"%PDF-", b"y" * 100])
    )

    response = client.get(PDF_ROUTE, params={"url": PDF_URL})
    assert response.status_code == 413


def test_route_streams_pdf_successfully(api_client, monkeypatch):
    client, _ = api_client
    monkeypatch.setattr(stocks, "get_settings", lambda: _fake_settings(PDF_PROXY_MAX_BYTES=1024))
    body = b"%PDF-1.4\nhello-pdf"
    monkeypatch.setattr(
        stocks, "open_pdf_stream", lambda url, **kw: FakeStream([body])
    )

    response = client.get(PDF_ROUTE, params={"url": PDF_URL})
    assert response.status_code == 200
    assert response.content == body
    assert response.headers["content-type"].startswith("application/pdf")


def test_route_returns_503_when_concurrency_exhausted(api_client, monkeypatch):
    client, _ = api_client
    monkeypatch.setattr(stocks, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(
        stocks, "open_pdf_stream", lambda url, **kw: FakeStream([b"%PDF-ok"])
    )

    limiter = pdf_delivery.get_pdf_limiter()
    acquired = [limiter.try_acquire() for _ in range(limiter.capacity)]
    try:
        assert all(acquired)
        response = client.get(PDF_ROUTE, params={"url": PDF_URL})
        assert response.status_code == 503
        assert "retry-after" in {k.lower() for k in response.headers.keys()}
    finally:
        for _ in acquired:
            limiter.release()


def test_route_rate_limit_returns_429(api_client, monkeypatch):
    client, _ = api_client
    monkeypatch.setattr(
        stocks, "get_settings", lambda: _fake_settings(PDF_PROXY_RATE_LIMIT_PER_MINUTE=2)
    )
    monkeypatch.setattr(
        stocks, "open_pdf_stream", lambda url, **kw: FakeStream([b"%PDF-ok"])
    )

    assert client.get(PDF_ROUTE, params={"url": PDF_URL}).status_code == 200
    assert client.get(PDF_ROUTE, params={"url": PDF_URL}).status_code == 200
    blocked = client.get(PDF_ROUTE, params={"url": PDF_URL})
    assert blocked.status_code == 429
    assert "retry-after" in {k.lower() for k in blocked.headers.keys()}
