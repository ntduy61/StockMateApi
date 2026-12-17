"""Smoke test HTTP thật cho backend local + MariaDB test (Phase 02E / Task 09).

Chỉ gọi endpoint đọc dữ liệu nội bộ (DB) — KHÔNG gọi nguồn ngoài, KHÔNG ghi dữ
liệu production, KHÔNG dùng credential production.

Cách dùng (server phải chạy trước, trỏ DB test):
    python scripts/smoke_api_02e.py --base-url http://127.0.0.1:18080 \
        --output ../STOCKMATE_2_PHASE_02E/EVIDENCE/smoke_api_02e.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

PASSWORD = "SmokeTest!123"


def _request(method: str, url: str, *, body=None, token=None, form=False):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
            elapsed = (time.perf_counter() - started) * 1000
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = raw[:200].decode("utf-8", "replace")
            return response.status, payload, round(elapsed, 1)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw[:200].decode("utf-8", "replace")
        elapsed = (time.perf_counter() - started) * 1000
        return exc.code, payload, round(elapsed, 1)


def _shape(payload):
    if isinstance(payload, dict):
        keys = sorted(payload.keys())[:12]
        summary = {"type": "object", "keys": keys}
        if "items" in payload and isinstance(payload["items"], list):
            summary["items"] = len(payload["items"])
        if "total" in payload:
            summary["total"] = payload["total"]
        return summary
    if isinstance(payload, list):
        return {"type": "list", "length": len(payload)}
    return {"type": type(payload).__name__}


def run(base_url: str) -> dict:
    base = base_url.rstrip("/")
    suffix = uuid.uuid4().hex[:8]
    username = f"smoke_{suffix}"
    results = []

    def record(name, method, path, expected, *, body=None, token=None, form=False):
        status, payload, elapsed = _request(
            method, f"{base}{path}", body=body, token=token, form=form
        )
        ok = status in expected
        results.append(
            {
                "name": name,
                "method": method,
                "endpoint": path,
                "expected_status": sorted(expected),
                "actual_status": status,
                "latency_ms": elapsed,
                "response": _shape(payload),
                "result": "PASS" if ok else "FAIL",
                "detail": None
                if ok
                else (
                    payload.get("detail")
                    if isinstance(payload, dict)
                    else str(payload)[:200]
                ),
            }
        )
        return status, payload

    record("health_live", "GET", "/api/health/live", {200})
    record("stock_list", "GET", "/api/stocks?page=1&page_size=5", {200})
    record("stock_detail", "GET", "/api/stocks/B001", {200})
    record("stock_prices", "GET", "/api/stocks/B001/prices?page=1&page_size=5", {200})
    record("price_latest", "GET", "/api/stocks/B001/price/latest", {200})
    record("financials", "GET", "/api/stocks/B001/financials?limit=4", {200})
    record(
        "financial_indicators",
        "GET",
        "/api/stocks/B001/financial_indicators?pageSize=4",
        {200},
    )
    record("valuation_latest", "GET", "/api/stocks/B001/valuation/latest", {200, 404})
    record("news_list", "GET", "/api/news?page=1&page_size=5", {200})
    record("news_categories", "GET", "/api/news-categories", {200})
    record("stock_filter_metrics", "GET", "/api/stock-filters/metrics", {200})

    # Auth end-to-end trên DB test.
    record(
        "register",
        "POST",
        "/api/auth/register",
        {201},
        body={
            "username": username,
            "email": f"{username}@example.com",
            "password": PASSWORD,
            "full_name": "Smoke User",
        },
    )
    _status, tokens = record(
        "login",
        "POST",
        "/api/auth/login",
        {200},
        body={"username": username, "password": PASSWORD},
        form=True,
    )
    token = tokens.get("access_token") if isinstance(tokens, dict) else None

    record("me", "GET", "/api/auth/me", {200}, token=token)
    record("notifications", "GET", "/api/notifications", {200}, token=token)
    record("price_alerts", "GET", "/api/price-alerts", {200}, token=token)
    record(
        "create_alert_up",
        "POST",
        "/api/price-alerts",
        {201},
        body={"symbol": "B001", "target_price": 20000, "direction": "UP"},
        token=token,
    )
    record("portfolios", "GET", "/api/portfolio/", {200}, token=token)
    record("watchlist", "GET", "/api/watchlist", {200}, token=token)
    _status, portfolio = record(
        "create_portfolio",
        "POST",
        "/api/portfolio/",
        {200, 201},
        body={"name": f"Smoke {suffix}"},
        token=token,
    )
    portfolio_id = None
    if isinstance(portfolio, dict):
        portfolio_id = portfolio.get("id") or (portfolio.get("data") or {}).get("id")
    if portfolio_id:
        record(
            "portfolio_summary",
            "GET",
            f"/api/portfolio/{portfolio_id}/summary",
            {200},
            token=token,
        )
        record(
            "fee_settings",
            "GET",
            f"/api/portfolio/{portfolio_id}/fee-settings",
            {200},
            token=token,
        )

    # Contract 401.
    record("me_without_token", "GET", "/api/auth/me", {401})
    record(
        "alert_without_token",
        "POST",
        "/api/price-alerts",
        {401},
        body={"symbol": "B001", "target_price": 1000},
    )

    total = len(results)
    passed = sum(1 for item in results if item["result"] == "PASS")
    return {
        "base_url": base,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "results": results,
    }


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:18080")
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    payload = run(args.base_url)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    return 0 if payload["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
