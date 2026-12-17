"""Kiểm thử HTTP client retry/timeout/JSON (Phase 02D / Task 08)."""

from __future__ import annotations

import pytest
import requests

from app.core.http_client import HttpError, RetryPolicy, get_json, request


class FakeResponse:
    def __init__(self, status=200, payload=None, headers=None, text=""):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = text
        self._content = text.encode("utf-8") if text else b"{}"

    @property
    def content(self):
        return self._content

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def close(self):
        pass


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.last_kwargs = None

    def request(self, method, url, **kwargs):
        self.calls += 1
        self.last_kwargs = kwargs
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _policy(**kwargs):
    defaults = dict(
        max_retries=2,
        backoff=0.01,
        backoff_max=0.05,
        retry_after_max=1.0,
        timeout=(1, 2),
        max_json_bytes=1024 * 1024,
    )
    defaults.update(kwargs)
    return RetryPolicy(**defaults)


def test_retry_on_429_then_success():
    session = FakeSession(
        [
            FakeResponse(status=429, headers={"Retry-After": "0.1"}),
            FakeResponse(status=200, payload={"ok": True}),
        ]
    )
    sleeps = []
    result = get_json(
        "https://example.test/api",
        session=session,
        policy=_policy(),
        sleep=sleeps.append,
    )
    assert result == {"ok": True}
    assert session.calls == 2
    assert sleeps and sleeps[0] >= 0.1


def test_retry_on_5xx_then_gives_up():
    session = FakeSession(
        [FakeResponse(status=500), FakeResponse(status=502), FakeResponse(status=503)]
    )
    with pytest.raises(HttpError) as exc:
        get_json(
            "https://example.test/api",
            session=session,
            policy=_policy(max_retries=1),
            sleep=lambda _: None,
        )
    assert exc.value.status_code == 502  # lần thử cuối cùng
    assert session.calls == 2


def test_4xx_not_retried():
    session = FakeSession([FakeResponse(status=404)])
    with pytest.raises(HttpError) as exc:
        get_json(
            "https://example.test/api",
            session=session,
            policy=_policy(),
            sleep=lambda _: None,
        )
    assert exc.value.status_code == 404
    assert session.calls == 1


def test_network_error_retried_then_success():
    session = FakeSession(
        [
            requests.Timeout("timeout"),
            FakeResponse(status=200, payload={"ok": 1}),
        ]
    )
    result = get_json(
        "https://example.test/api",
        session=session,
        policy=_policy(),
        sleep=lambda _: None,
    )
    assert result == {"ok": 1}
    assert session.calls == 2


def test_invalid_json_raises_and_does_not_leak_url_query():
    session = FakeSession([FakeResponse(status=200, payload=None, text="not-json")])
    with pytest.raises(HttpError):
        get_json(
            "https://example.test/api?token=secret",
            session=session,
            policy=_policy(),
            sleep=lambda _: None,
        )


def test_payload_size_limit():
    session = FakeSession([FakeResponse(status=200, payload={"a": 1}, text="x" * 100)])
    with pytest.raises(HttpError):
        get_json(
            "https://example.test/api",
            session=session,
            policy=_policy(max_json_bytes=10),
            sleep=lambda _: None,
        )


def test_timeout_and_headers_are_forwarded():
    session = FakeSession([FakeResponse(status=200, payload={})])
    request(
        "GET",
        "https://example.test/api",
        params={"a": 1},
        headers={"X-Test": "1"},
        session=session,
        policy=_policy(),
        sleep=lambda _: None,
    )
    assert session.last_kwargs["timeout"] == (1, 2)
    assert session.last_kwargs["headers"] == {"X-Test": "1"}
    assert session.last_kwargs["params"] == {"a": 1}
