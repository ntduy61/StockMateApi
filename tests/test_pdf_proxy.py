"""Unit test bảo vệ SSRF cho 2 endpoint proxy PDF (Task 05).

Hoàn toàn offline:
- DNS được **giả lập** bằng resolver inject (không gọi mạng thật).
- HTTP được giả lập bằng connection factory (không gửi request nào ra ngoài).
"""

import pytest
from fastapi.testclient import TestClient

from app.core import pdf_proxy
from app.core.config import Settings
from app.core.pdf_proxy import (
    PdfProxyError,
    PdfStream,
    is_public_ip,
    open_pdf_stream,
    validate_target,
)
from app.main import app

ALLOWED = ("cafef.vn", "cafefnew.mediacdn.vn")


def resolver_public(host, port):  # noqa: ARG001
    return ["93.184.216.34"]


def resolver_localhost(host, port):  # noqa: ARG001
    return ["127.0.0.1"]


def resolver_private(host, port):  # noqa: ARG001
    return ["10.0.0.5"]


def resolver_ipv6_loopback(host, port):  # noqa: ARG001
    return ["::1"]


def resolver_ipv6_ula(host, port):  # noqa: ARG001
    return ["fd00::1"]


def resolver_ipv6_linklocal(host, port):  # noqa: ARG001
    return ["fe80::1"]


def resolver_mapped_loopback(host, port):  # noqa: ARG001
    return ["::ffff:127.0.0.1"]


def resolver_metadata(host, port):  # noqa: ARG001
    return ["169.254.169.254"]


# ---------------------------------------------------------------- validate_target
@pytest.mark.parametrize(
    "url",
    [
        "http://cafef.vn/a.pdf",           # không phải HTTPS
        "ftp://cafef.vn/a.pdf",            # scheme khác
        "file:///etc/passwd",              # scheme nội bộ
        "https://evil.com/a.pdf",          # host ngoài allowlist
        "https://cafef.vn.evil.com/a.pdf",  # substring/prefix attack
        "https://evilcafef.vn/a.pdf",      # substring attack
        "https://user:pass@cafef.vn/a.pdf",  # userinfo
        "https://cafef.vn:8443/a.pdf",     # cổng lạ
        "https://93.184.216.34/a.pdf",     # IP literal
        "",
    ],
)
def test_validate_target_rejects_bad_urls(url):
    with pytest.raises(PdfProxyError):
        validate_target(url, allowed_hosts=ALLOWED, resolver=resolver_public)


@pytest.mark.parametrize(
    "resolver",
    [
        resolver_localhost,
        resolver_private,
        resolver_ipv6_loopback,
        resolver_ipv6_ula,
        resolver_ipv6_linklocal,
        resolver_mapped_loopback,
        resolver_metadata,
    ],
)
def test_validate_target_blocks_non_public_ips(resolver):
    with pytest.raises(PdfProxyError) as excinfo:
        validate_target("https://cafef.vn/a.pdf", allowed_hosts=ALLOWED, resolver=resolver)
    assert excinfo.value.status_code in (400, 403)


def test_validate_target_rejects_hostname_that_is_localhost():
    with pytest.raises(PdfProxyError) as excinfo:
        validate_target("https://localhost/a.pdf", allowed_hosts=ALLOWED, resolver=resolver_localhost)
    assert excinfo.value.status_code == 403


def test_validate_target_accepts_allowlisted_host_and_pins_ip():
    target = validate_target(
        "https://cafef.vn/du-lieu/bao-cao.pdf?x=1",
        allowed_hosts=ALLOWED,
        resolver=resolver_public,
    )
    assert target.host == "cafef.vn"
    assert target.port == 443
    assert target.ip == "93.184.216.34"          # IP đã ghim
    assert target.request_path == "/du-lieu/bao-cao.pdf?x=1"


def test_validate_target_does_not_resolve_twice():
    calls = []

    def counting_resolver(host, port):  # noqa: ARG001
        calls.append(host)
        return ["93.184.216.34"]

    target = validate_target("https://cafef.vn/a.pdf", allowed_hosts=ALLOWED, resolver=counting_resolver)
    assert calls == ["cafef.vn"]
    assert target.ip == "93.184.216.34"


def test_is_public_ip_matrix():
    assert is_public_ip("93.184.216.34") is True
    assert is_public_ip("8.8.8.8") is True
    for bad in [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.5.4",
        "192.168.1.10",
        "169.254.169.254",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fd00::1",
        "fe80::1",
        "::ffff:127.0.0.1",
        "not-an-ip",
    ]:
        assert is_public_ip(bad) is False, bad


# ------------------------------------------------------------------- fakes
class FakeResponse:
    def __init__(self, status=200, headers=None, body=b""):
        self.status = status
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._body = body
        self._pos = 0
        self.closed = False

    def getheader(self, name, default=None):
        return self._headers.get(str(name).lower(), default)

    def read(self, amt=None):
        if self._pos >= len(self._body):
            return b""
        if amt is None:
            chunk = self._body[self._pos:]
        else:
            chunk = self._body[self._pos:self._pos + amt]
        self._pos += len(chunk)
        return chunk

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, response):
        self._response = response
        self.closed = False
        self.requests = []

    def request(self, method, path, headers=None):
        self.requests.append((method, path, headers))

    def getresponse(self):
        return self._response

    def close(self):
        self.closed = True


def make_settings(**overrides) -> Settings:
    data = {
        "JWT_SECRET_KEY": "a-very-long-and-strong-test-secret-0123456789",
        "PDF_PROXY_ALLOWED_HOSTS": ",".join(ALLOWED),
        "PDF_PROXY_MAX_BYTES": 20 * 1024 * 1024,
        "PDF_PROXY_TIMEOUT": 5,
        "PDF_PROXY_MAX_REDIRECTS": 0,
    }
    data.update(overrides)
    return Settings(_env_file=None, **data)


def single_connection(response, bucket=None):
    """Factory trả về đúng 1 connection (ghi lại để assert đã đóng)."""
    def factory(target, timeout):  # noqa: ARG001
        conn = FakeConnection(response)
        if bucket is not None:
            bucket.append(conn)
        return conn

    return factory


PDF_BODY = b"%PDF-1.7\n" + b"0" * 512 + b"\n%%EOF\n"


# --------------------------------------------------------------- open_pdf_stream
def test_open_pdf_stream_success_streams_full_body():
    response = FakeResponse(headers={"Content-Type": "application/pdf"}, body=PDF_BODY)
    stream = open_pdf_stream(
        "https://cafef.vn/a.pdf",
        settings=make_settings(),
        resolver=resolver_public,
        connection_factory=single_connection(response),
    )

    try:
        content = b"".join(stream.iter_chunks())
    finally:
        stream.close()

    assert content == PDF_BODY
    assert stream.total_sent == len(PDF_BODY)


def test_open_pdf_stream_rejects_non_pdf_content_type():
    response = FakeResponse(headers={"Content-Type": "text/html"}, body=PDF_BODY)
    bucket = []

    with pytest.raises(PdfProxyError) as excinfo:
        open_pdf_stream(
            "https://cafef.vn/a.pdf",
            settings=make_settings(),
            resolver=resolver_public,
            connection_factory=single_connection(response, bucket),
        )

    assert excinfo.value.status_code == 502
    assert response.closed is True
    assert bucket[0].closed is True


def test_open_pdf_stream_rejects_invalid_pdf_signature():
    response = FakeResponse(
        headers={"Content-Type": "application/pdf"},
        body=b"<html>not a pdf</html>",
    )

    with pytest.raises(PdfProxyError) as excinfo:
        open_pdf_stream(
            "https://cafef.vn/a.pdf",
            settings=make_settings(),
            resolver=resolver_public,
            connection_factory=single_connection(response),
        )

    assert excinfo.value.status_code == 502
    assert response.closed is True


def test_open_pdf_stream_rejects_empty_body():
    response = FakeResponse(headers={"Content-Type": "application/pdf"}, body=b"")

    with pytest.raises(PdfProxyError):
        open_pdf_stream(
            "https://cafef.vn/a.pdf",
            settings=make_settings(),
            resolver=resolver_public,
            connection_factory=single_connection(response),
        )


def test_open_pdf_stream_rejects_oversized_content_length():
    response = FakeResponse(
        headers={"Content-Type": "application/pdf", "Content-Length": "999999999"},
        body=PDF_BODY,
    )
    bucket = []

    with pytest.raises(PdfProxyError) as excinfo:
        open_pdf_stream(
            "https://cafef.vn/a.pdf",
            settings=make_settings(PDF_PROXY_MAX_BYTES=1024),
            resolver=resolver_public,
            connection_factory=single_connection(response, bucket),
        )

    assert excinfo.value.status_code == 413
    assert bucket[0].closed is True


def test_open_pdf_stream_ignores_missing_content_length_and_limits_stream():
    """Không có Content-Length: vẫn phải chặn khi vượt giới hạn thực tế."""
    body = b"%PDF-1.7\n" + b"A" * 5000
    response = FakeResponse(headers={"Content-Type": "application/pdf"}, body=body)

    stream = open_pdf_stream(
        "https://cafef.vn/a.pdf",
        settings=make_settings(PDF_PROXY_MAX_BYTES=1024),
        resolver=resolver_public,
        connection_factory=single_connection(response),
    )

    received = 0
    with pytest.raises(PdfProxyError) as excinfo:
        try:
            for chunk in stream.iter_chunks():
                received += len(chunk)
        finally:
            stream.close()

    assert excinfo.value.status_code == 413
    assert response.closed is True
    assert received <= 1024 + pdf_proxy.CHUNK_SIZE


def test_open_pdf_stream_does_not_follow_redirect_by_default():
    response = FakeResponse(status=302, headers={"Location": "https://cafef.vn/other.pdf"})
    bucket = []

    with pytest.raises(PdfProxyError) as excinfo:
        open_pdf_stream(
            "https://cafef.vn/a.pdf",
            settings=make_settings(),
            resolver=resolver_public,
            connection_factory=single_connection(response, bucket),
        )

    assert excinfo.value.status_code == 502
    assert bucket[0].closed is True


def test_open_pdf_stream_revalidates_redirect_destination():
    """Redirect sang host ngoài allowlist phải bị chặn dù đã bật follow."""
    response = FakeResponse(status=302, headers={"Location": "https://evil.com/steal.pdf"})

    with pytest.raises(PdfProxyError) as excinfo:
        open_pdf_stream(
            "https://cafef.vn/a.pdf",
            settings=make_settings(PDF_PROXY_MAX_REDIRECTS=2),
            resolver=resolver_public,
            connection_factory=single_connection(response),
        )

    assert excinfo.value.status_code == 403


def test_open_pdf_stream_follows_allowed_redirect():
    responses = [
        FakeResponse(status=302, headers={"Location": "/moved.pdf"}),
        FakeResponse(headers={"Content-Type": "application/pdf"}, body=PDF_BODY),
    ]
    bucket = []

    def factory(target, timeout):  # noqa: ARG001
        conn = FakeConnection(responses[len(bucket)])
        bucket.append(conn)
        return conn

    stream = open_pdf_stream(
        "https://cafef.vn/a.pdf",
        settings=make_settings(PDF_PROXY_MAX_REDIRECTS=1),
        resolver=resolver_public,
        connection_factory=factory,
    )
    try:
        content = b"".join(stream.iter_chunks())
    finally:
        stream.close()

    assert content == PDF_BODY
    assert len(bucket) == 2
    assert all(conn.closed for conn in bucket)


def test_open_pdf_stream_maps_connection_error_to_502():
    def factory(target, timeout):  # noqa: ARG001
        raise OSError("network down")

    with pytest.raises(PdfProxyError) as excinfo:
        open_pdf_stream(
            "https://cafef.vn/a.pdf",
            settings=make_settings(),
            resolver=resolver_public,
            connection_factory=factory,
        )

    assert excinfo.value.status_code == 502


def test_pdf_stream_close_is_idempotent():
    response = FakeResponse(headers={"Content-Type": "application/pdf"}, body=PDF_BODY)
    connection = FakeConnection(response)
    stream = PdfStream(connection, response, max_bytes=1024, content_type="application/pdf")

    stream.close()
    stream.close()

    assert response.closed is True
    assert connection.closed is True


# ------------------------------------------------ route-level SSRF protection
PDF_ROUTES = [
    "/api/stocks/ABC/documents/pdf",
    "/api/stocks/ABC/v2/documents/pdf",
]


@pytest.mark.parametrize("route", PDF_ROUTES)
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:3306/",                    # cleartext + loopback
        "https://127.0.0.1/secret.pdf",              # IP literal loopback
        "https://169.254.169.254/latest/meta-data",  # cloud metadata
        "https://evil.example.com/x.pdf",            # host ngoài allowlist
        "https://cafef.vn.evil.example/x.pdf",       # prefix attack
        "https://cafef.vn:8443/x.pdf",               # cổng lạ
        "https://user:pass@cafef.vn/x.pdf",          # userinfo
    ],
)
def test_pdf_routes_reject_ssrf_targets(route, url):
    """Cả 2 endpoint proxy PDF đều phải chặn SSRF (không cần mạng/DNS)."""
    with TestClient(app) as client:
        response = client.get(route, params={"url": url})

    assert response.status_code in (400, 403)
    assert "127.0.0.1" not in response.text
    assert "169.254.169.254" not in response.text


@pytest.mark.parametrize("route", PDF_ROUTES)
def test_pdf_routes_error_message_is_generic(route):
    with TestClient(app) as client:
        response = client.get(route, params={"url": "http://10.0.0.1/x.pdf"})

    assert response.status_code == 400
    assert response.json()["detail"] == "Chỉ hỗ trợ URL HTTPS"
