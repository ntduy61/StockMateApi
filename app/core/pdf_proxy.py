"""Tải PDF qua proxy an toàn — chống SSRF (Phase 02A).

Cơ chế bảo vệ:
1. Chỉ chấp nhận **HTTPS**, cổng 443.
2. **Allowlist hostname chính xác** (không substring, không wildcard) lấy từ cấu hình.
3. Từ chối URL có ``user:pass@`` (một kỹ thuật đánh lừa parser).
4. Phân giải DNS rồi **chặn toàn bộ IP không public**: loopback, private, link-local,
   reserved, multicast, unspecified, CGNAT — cả IPv4 và IPv6.
5. **Chống DNS rebinding**: IP đã validate được *ghim* (pin) và dùng để mở socket;
   SNI + header ``Host`` vẫn là hostname. Hostname không được resolve lại lúc connect.
6. **Không tự động follow redirect** (mặc định 0). Nếu cấu hình cho phép, mỗi
   ``Location`` được validate lại đầy đủ (scheme + allowlist + IP) trước khi gọi.
7. Có timeout, giới hạn kích thước tải (mặc định 20 MB) **kể cả khi thiếu
   Content-Length** — kiểm tra luỹ kế trong lúc stream.
8. Stream từng chunk (không nạp toàn bộ file vào RAM), kiểm tra ``Content-Type``
   và chữ ký ``%PDF-`` ở chunk đầu.
9. Luôn đóng response + socket khi lỗi hoặc khi vượt giới hạn.
"""

from __future__ import annotations

import http.client
import ipaddress
import logging
import socket
import ssl
from dataclasses import dataclass
from typing import Callable, Iterator
from urllib.parse import urljoin, urlsplit

from app.core.config import get_settings
from app.core.sanitize import GENERIC_UPSTREAM_ERROR

logger = logging.getLogger(__name__)

#: Giới hạn mặc định 20 MB.
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
#: Số byte đọc trước để kiểm tra chữ ký PDF.
SNIFF_BYTES = 2048
#: Số byte mỗi lần đọc khi stream.
CHUNK_SIZE = 64 * 1024
#: Cổng được phép (chỉ HTTPS chuẩn).
ALLOWED_PORTS = (443,)
#: Độ dài URL tối đa được chấp nhận.
MAX_URL_LENGTH = 4096
#: Chữ ký file PDF hợp lệ.
PDF_MAGIC = b"%PDF-"
#: Content-Type được chấp nhận.
ALLOWED_CONTENT_TYPES = (
    "application/pdf",
    "application/x-pdf",
    "application/octet-stream",
    "binary/octet-stream",
)
#: Mã redirect được xử lý (chỉ khi bật PDF_PROXY_MAX_REDIRECTS > 0).
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}


class PdfProxyError(Exception):
    """Lỗi proxy PDF — ``status_code`` dùng trực tiếp cho HTTP response."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


@dataclass(frozen=True)
class ValidatedTarget:
    """Đích đã được validate + IP đã ghim."""

    url: str
    host: str
    port: int
    request_path: str
    ip: str


#: Hàm phân giải DNS (có thể inject trong unit test — không gọi mạng thật).
Resolver = Callable[[str, int], list[str]]
#: Factory tạo connection (inject trong test).
ConnectionFactory = Callable[["ValidatedTarget", float], "PinnedHTTPSConnection"]


def is_public_ip(ip_text: str) -> bool:
    """True nếu IP là public (không thuộc dải nội bộ/đặc biệt)."""
    try:
        ip = ipaddress.ip_address(str(ip_text).split("%", 1)[0])
    except ValueError:
        return False

    # IPv6 ánh xạ IPv4 (::ffff:127.0.0.1) — kiểm tra theo IPv4.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False

    return ip.is_global


def _default_resolver(host: str, port: int) -> list[str]:
    """Phân giải DNS mặc định (IPv4 + IPv6)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _normalize_host(hostname: str) -> str:
    host = hostname.strip().rstrip(".").lower()
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        host = host.encode("idna").decode("ascii")
    return host


def validate_target(
    raw_url: str,
    *,
    allowed_hosts: tuple[str, ...] | None = None,
    resolver: Resolver | None = None,
) -> ValidatedTarget:
    """Validate URL và trả về ``ValidatedTarget`` hoặc raise ``PdfProxyError``."""
    settings = get_settings()
    hosts = allowed_hosts if allowed_hosts is not None else settings.pdf_proxy_allowed_hosts
    resolve = resolver or _default_resolver

    if not raw_url or not str(raw_url).strip():
        raise PdfProxyError(400, "Thiếu tham số URL tài liệu")

    url = str(raw_url).strip()
    if len(url) > MAX_URL_LENGTH:
        raise PdfProxyError(400, "URL tài liệu quá dài")

    try:
        parts = urlsplit(url)
    except ValueError:
        raise PdfProxyError(400, "URL tài liệu không hợp lệ")

    if parts.scheme.lower() != "https":
        raise PdfProxyError(400, "Chỉ hỗ trợ URL HTTPS")

    if parts.username or parts.password:
        raise PdfProxyError(400, "URL tài liệu không hợp lệ")

    if parts.hostname is None:
        raise PdfProxyError(400, "URL tài liệu không hợp lệ")

    host = _normalize_host(parts.hostname)

    # Chỉ chấp nhận hostname (không nhận IP literal kể cả IP public).
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise PdfProxyError(400, "URL tài liệu không hợp lệ")

    if host not in tuple(h.lower() for h in hosts):
        raise PdfProxyError(403, "Nguồn tài liệu không được phép")

    try:
        port = parts.port or 443
    except ValueError:
        raise PdfProxyError(400, "URL tài liệu không hợp lệ")

    if port not in ALLOWED_PORTS:
        raise PdfProxyError(400, "Cổng của URL tài liệu không được phép")

    try:
        resolved_ips = resolve(host, port)
    except OSError:
        raise PdfProxyError(502, "Không thể phân giải tên miền của tài liệu")

    resolved_ips = [ip for ip in resolved_ips if ip]
    if not resolved_ips:
        raise PdfProxyError(502, "Không thể phân giải tên miền của tài liệu")

    for ip in resolved_ips:
        if not is_public_ip(ip):
            logger.warning("Chặn SSRF: host %s phân giải tới IP không public", host)
            raise PdfProxyError(403, "Nguồn tài liệu không được phép")

    request_path = parts.path or "/"
    if parts.query:
        request_path = f"{request_path}?{parts.query}"

    return ValidatedTarget(
        url=url,
        host=host,
        port=port,
        request_path=request_path,
        ip=resolved_ips[0],
    )


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection ghim IP đã validate (chống DNS rebinding).

    - TCP connect tới ``pinned_ip``.
    - TLS SNI + header ``Host`` dùng ``host`` (hostname thật).
    """

    def __init__(
        self,
        host: str,
        pinned_ip: str,
        port: int = 443,
        *,
        timeout: float = 15.0,
        context: ssl.SSLContext | None = None,
    ):
        super().__init__(host=host, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:  # noqa: D401 - ghi đè của http.client
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def _default_connection_factory(
    target: ValidatedTarget,
    timeout: float,
) -> PinnedHTTPSConnection:
    context = ssl.create_default_context()
    return PinnedHTTPSConnection(
        target.host,
        target.ip,
        target.port,
        timeout=timeout,
        context=context,
    )


def _request_headers() -> dict[str, str]:
    return {
        "User-Agent": "Mozilla/5.0 (StockMate PDF proxy)",
        "Accept": "application/pdf,*/*",
        "Referer": "https://cafef.vn/",
        # Không nhận nén: bảo đảm byte nhận được chính là byte PDF.
        "Accept-Encoding": "identity",
        "Connection": "close",
    }


class PdfStream:
    """Bọc response HTTP để stream PDF có giới hạn kích thước."""

    def __init__(
        self,
        connection: http.client.HTTPConnection,
        response: http.client.HTTPResponse,
        *,
        max_bytes: int,
        content_type: str,
    ):
        self._connection = connection
        self._response = response
        self._max_bytes = max_bytes
        self.content_type = content_type
        self._closed = False
        self._sent = 0
        self._sniffed = False
        self._pending: bytes | None = None

    # --------------------------------------------------------------- helpers
    def _read_sniff(self) -> bytes:
        """Đọc khối đầu tiên và kiểm tra chữ ký PDF."""
        chunk = self._response.read(min(SNIFF_BYTES, self._max_bytes))
        if not chunk:
            raise PdfProxyError(502, "File PDF rỗng")
        if not chunk.startswith(PDF_MAGIC):
            raise PdfProxyError(502, "Nội dung tải về không phải file PDF hợp lệ")
        self._sent = len(chunk)
        self._sniffed = True
        return chunk

    def prime(self) -> None:
        """Đọc trước khối đầu để phát hiện lỗi **trước khi** trả header cho client."""
        if self._pending is None:
            self._pending = self._read_sniff()

    def iter_chunks(self) -> Iterator[bytes]:
        """Sinh từng chunk; raise ``PdfProxyError`` nếu vượt ``max_bytes``."""
        if self._pending is None:
            self._pending = self._read_sniff()

        first, self._pending = self._pending, None
        yield first

        while True:
            chunk = self._response.read(CHUNK_SIZE)
            if not chunk:
                break
            self._sent += len(chunk)
            if self._sent > self._max_bytes:
                raise PdfProxyError(
                    413,
                    "Tài liệu vượt quá giới hạn kích thước cho phép",
                )
            yield chunk

    @property
    def total_sent(self) -> int:
        return self._sent

    # ---------------------------------------------------------------- cleanup
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._response.close()
        except Exception:
            logger.debug("Không đóng được response PDF", exc_info=False)
        try:
            self._connection.close()
        except Exception:
            logger.debug("Không đóng được connection PDF", exc_info=False)

    def __enter__(self) -> "PdfStream":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def __del__(self):  # pragma: no cover - phòng hờ
        try:
            self.close()
        except Exception:
            pass


def _parse_content_type(raw: str | None) -> str:
    if not raw:
        return ""
    return raw.split(";", 1)[0].strip().lower()


def _content_type_is_pdf(content_type: str) -> bool:
    if not content_type:
        # Không có header Content-Type: vẫn chấp nhận vì đã kiểm tra chữ ký %PDF-.
        return True
    return content_type in ALLOWED_CONTENT_TYPES or "pdf" in content_type


def open_pdf_stream(
    raw_url: str,
    *,
    settings=None,
    resolver: Resolver | None = None,
    connection_factory: ConnectionFactory | None = None,
    max_redirects: int | None = None,
) -> PdfStream:
    """Mở stream PDF đã validate SSRF.

    Raise ``PdfProxyError`` cho mọi trường hợp không hợp lệ; caller map sang HTTP.
    """
    cfg = settings or get_settings()
    allowed_hosts = cfg.pdf_proxy_allowed_hosts
    max_bytes = int(cfg.PDF_PROXY_MAX_BYTES)
    timeout = float(cfg.PDF_PROXY_TIMEOUT)
    redirects_allowed = (
        int(cfg.PDF_PROXY_MAX_REDIRECTS) if max_redirects is None else int(max_redirects)
    )
    make_connection = connection_factory or _default_connection_factory

    current_url = raw_url
    hops = 0

    while True:
        target = validate_target(
            current_url,
            allowed_hosts=allowed_hosts,
            resolver=resolver,
        )

        connection = None

        try:
            connection = make_connection(target, timeout)
            connection.request("GET", target.request_path, headers=_request_headers())
            response = connection.getresponse()
        except PdfProxyError:
            if connection is not None:
                connection.close()
            raise
        except Exception as exc:
            if connection is not None:
                connection.close()
            logger.warning(
                "Không kết nối được nguồn PDF (loại lỗi: %s)", type(exc).__name__
            )
            raise PdfProxyError(502, GENERIC_UPSTREAM_ERROR)

        status = getattr(response, "status", 0)

        if status in _REDIRECT_STATUSES:
            location = response.getheader("Location") or ""
            response.close()
            connection.close()

            if not location or hops >= redirects_allowed:
                raise PdfProxyError(
                    502,
                    "Nguồn tài liệu yêu cầu chuyển hướng không được phép",
                )

            hops += 1
            current_url = urljoin(target.url, location)
            logger.info("Theo redirect PDF (%s/%s) — sẽ validate lại đích", hops, redirects_allowed)
            continue

        if status != 200:
            response.close()
            connection.close()
            logger.warning("Nguồn PDF trả về HTTP %s", status)
            raise PdfProxyError(502, GENERIC_UPSTREAM_ERROR)

        content_type = _parse_content_type(response.getheader("Content-Type"))
        if not _content_type_is_pdf(content_type):
            response.close()
            connection.close()
            raise PdfProxyError(502, "URL không trả về tài liệu PDF")

        declared_length = response.getheader("Content-Length")
        if declared_length:
            try:
                declared = int(str(declared_length).strip())
            except ValueError:
                declared = None
            if declared is not None and declared > max_bytes:
                response.close()
                connection.close()
                raise PdfProxyError(
                    413,
                    "Tài liệu vượt quá giới hạn kích thước cho phép",
                )

        stream = PdfStream(
            connection,
            response,
            max_bytes=max_bytes,
            content_type=content_type or "application/pdf",
        )

        try:
            # Đọc trước khối đầu: nếu file rỗng/không phải PDF thì báo lỗi ngay,
            # không để client nhận HTTP 200 rồi bị cắt giữa chừng.
            stream.prime()
        except PdfProxyError:
            stream.close()
            raise
        except Exception as exc:
            stream.close()
            logger.warning(
                "Lỗi đọc khối PDF đầu tiên (loại lỗi: %s)", type(exc).__name__
            )
            raise PdfProxyError(502, GENERIC_UPSTREAM_ERROR)

        return stream


__all__ = [
    "ALLOWED_CONTENT_TYPES",
    "DEFAULT_MAX_BYTES",
    "PdfProxyError",
    "PdfStream",
    "PinnedHTTPSConnection",
    "ValidatedTarget",
    "is_public_ip",
    "open_pdf_stream",
    "validate_target",
]
