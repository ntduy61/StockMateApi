"""Xác minh benchmark Phase 02D + đo bổ sung Phase 02E (Task 13).

Mục tiêu:
- Giải thích **nhất quán** các con số 216 cache hit / 12 cache miss của Phase 02D
  bằng cách đếm request thật: warmup + measured, cache requests, hit/miss/stale/bypass.
- Đo cache OFF/ON, cold/warm cache, concurrency 1/5/10, public vs authenticated.
- Kiểm tra Authorization header khiến public endpoint bypass cache hay không.

Chỉ chạy trên MariaDB TEST (guard `tests/mariadb_guard.py`). Không load test
production, không gọi nguồn thật (mock CafeF), không dùng số liệu này làm SLA VPS.
"""

from __future__ import annotations

import argparse
import json
import logging
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

BASE_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
for path in (BASE_DIR, SCRIPTS_DIR, BASE_DIR / "tests"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import benchmark_api  # noqa: E402
import mariadb_guard  # noqa: E402


def _rss_mb() -> float | None:
    """RSS hiện tại (Windows) — không đo chính xác như trên Linux."""
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(
            handle, ctypes.byref(counters), counters.cb
        ):
            return round(counters.WorkingSetSize / (1024 * 1024), 1)
    except Exception:  # noqa: BLE001
        return None
    return None


def _dataset_size(engine) -> dict:
    tables = {
        "stocks": "stocks",
        "stock_prices": "stock_prices",
        "news": "news",
        "investment_transactions": "investment_transactions",
        "stock_financial_metrics": "stock_financial_metrics",
    }
    size = {}
    with engine.connect() as conn:
        for label, table in tables.items():
            size[label] = conn.exec_driver_sql(
                f"SELECT COUNT(*) FROM `{table}`"
            ).scalar()
    return size


def _cache_counter(header: str | None) -> str:
    if not header:
        return "bypass"
    value = header.strip().lower()
    return value if value in ("hit", "miss", "stale") else "other"


def _sequential(client, endpoints, *, requests_count: int, warmup: int):
    rows = []
    totals = {
        "warmup_requests": 0,
        "measured_requests": 0,
        "success": 0,
        "failed": 0,
        "cache_hit": 0,
        "cache_miss": 0,
        "cache_stale": 0,
        "cache_bypass": 0,
    }
    for name, path, headers, kind in endpoints:
        for _ in range(warmup):
            client.get(path, headers=headers)
            totals["warmup_requests"] += 1

        latencies = []
        for _ in range(requests_count):
            started = time.perf_counter()
            response = client.get(path, headers=headers)
            elapsed = (time.perf_counter() - started) * 1000
            latencies.append(elapsed)
            totals["measured_requests"] += 1
            if response.status_code < 400:
                totals["success"] += 1
            else:
                totals["failed"] += 1
            bucket = _cache_counter(response.headers.get("x-cache"))
            totals[f"cache_{bucket}"] = totals.get(f"cache_{bucket}", 0) + 1

        ordered = sorted(latencies)
        index95 = min(int(len(ordered) * 0.95), len(ordered) - 1)
        rows.append(
            {
                "name": name,
                "endpoint": path,
                "kind": kind,
                "status_code": response.status_code,
                "requests": requests_count,
                "p50_ms": round(statistics.median(ordered), 3),
                "p95_ms": round(ordered[index95], 3),
            }
        )
    return rows, totals


def _concurrent(client, path, *, headers, concurrency: int, requests_count: int):
    def one():
        started = time.perf_counter()
        response = client.get(path, headers=headers)
        return (time.perf_counter() - started) * 1000, response.status_code

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(lambda _: one(), range(requests_count)))

    latencies = sorted(item[0] for item in results)
    index95 = min(int(len(latencies) * 0.95), len(latencies) - 1)
    return {
        "endpoint": path,
        "concurrency": concurrency,
        "requests": requests_count,
        "p50_ms": round(statistics.median(latencies), 3),
        "p95_ms": round(latencies[index95], 3),
        "errors": sum(1 for _, status in results if status >= 400),
    }


def run(*, requests_count: int = 15, warmup: int = 4) -> dict:
    config = mariadb_guard.load_config(required=True)
    from sqlalchemy import create_engine

    from app.core.cache import get_cache, reset_cache
    from app.core.config import get_settings
    from app.core.db_safety import validate_database_config

    validate_database_config(
        app_env="testing",
        host=config.host,
        port=config.port,
        database=config.database,
        user=config.user,
        password=config.password,
    )

    engine = create_engine(config.url, pool_pre_ping=True)
    with engine.connect() as conn:
        current = conn.exec_driver_sql("SELECT DATABASE()").scalar()
        assert current == config.database, current
        version = conn.exec_driver_sql("SELECT VERSION()").scalar()

    output = {
        "environment": {
            "platform": sys.platform,
            "python": sys.version.split()[0],
            "mariadb": version,
            "database": config.database,
            "requests_per_endpoint": requests_count,
            "warmup_per_endpoint": warmup,
            "note": (
                "Số liệu local Windows + MariaDB test — KHÔNG phải SLA VPS, "
                "không load test production."
            ),
        },
        "modes": {},
    }

    for cache_enabled in (False, True):
        benchmark_api._apply_schema(engine)
        _user_id, portfolio_id, token = benchmark_api._seed(engine)
        client, factory = benchmark_api._build_client(engine)
        settings = get_settings()
        object.__setattr__(settings, "CACHE_ENABLED", bool(cache_enabled))
        reset_cache()

        auth_headers = {"Authorization": f"Bearer {token}"}
        endpoints = [
            ("stock_list", "/api/stocks?page=1&page_size=50", None, "public"),
            ("stock_detail", "/api/stocks/B001", None, "public"),
            (
                "stock_prices",
                "/api/stocks/B001/prices?page=1&page_size=100",
                None,
                "public",
            ),
            (
                "financial_indicators",
                "/api/stocks/B001/financial_indicators?pageSize=10",
                None,
                "public",
            ),
            (
                "news_list",
                "/api/news?category_id=0&page=1&page_size=20",
                None,
                "public",
            ),
            (
                "stock_filter_metrics",
                "/api/stock-filters/metrics",
                None,
                "public",
            ),
            (
                "portfolio_summary",
                f"/api/portfolio/{portfolio_id}/summary",
                auth_headers,
                "authenticated",
            ),
            (
                "portfolio_transactions",
                f"/api/portfolio/{portfolio_id}/transactions?limit=10&offset=0",
                auth_headers,
                "authenticated",
            ),
            ("market_overview", "/api/StockMarket", None, "public"),
            ("market_board", "/api/StockMarketBoard?floorcode=11", None, "public"),
            (
                "market_top10",
                "/api/stocks_top10?center_id=HOSE&type=UP",
                None,
                "public",
            ),
            (
                "market_map",
                "/api/stocks_market_map?type=1&category=0&center_id=1",
                None,
                "public",
            ),
            ("realtime", "/api/stocks/B001/realtime", None, "public"),
            ("financial_index", "/api/stocks/B001/financial_index", None, "public"),
        ]

        with patch(
            "app.api.v1.endpoints.stocks.requests.get", benchmark_api.fake_cafef_get
        ):
            rows, totals = _sequential(
                client,
                endpoints,
                requests_count=requests_count,
                warmup=warmup,
            )

            # Authorization trên endpoint công khai có bypass cache không?
            bypass = client.get(
                "/api/stocks?page=1&page_size=50", headers=auth_headers
            )

            concurrency_results = []
            if cache_enabled:
                for path in (
                    "/api/stocks?page=1&page_size=50",
                    "/api/stocks/B001",
                    "/api/news?category_id=0&page=1&page_size=20",
                ):
                    for concurrency in (1, 5, 10):
                        concurrency_results.append(
                            _concurrent(
                                client,
                                path,
                                headers=None,
                                concurrency=concurrency,
                                requests_count=10,
                            )
                        )

        cache_stats = get_cache().stats().as_dict()
        public_endpoints = sum(1 for row in rows if row["kind"] == "public")
        cacheable = public_endpoints

        output["modes"]["cache_on" if cache_enabled else "cache_off"] = {
            "cache_enabled": cache_enabled,
            "totals": totals,
            "accounting": {
                "endpoints": len(endpoints),
                "public_endpoints": public_endpoints,
                "cacheable_endpoints": cacheable,
                "issued_requests": len(endpoints) * (requests_count + warmup),
                "cache_requests": totals["cache_hit"]
                + totals["cache_miss"]
                + totals["cache_stale"],
                "explanation": (
                    "cache_requests = hit + miss + stale; warmup vẫn là request "
                    "thật nên được tính. bypass = request có Authorization/Cookie "
                    "hoặc endpoint không thuộc allowlist."
                ),
            },
            "public_request_with_authorization": {
                "status_code": bypass.status_code,
                "x_cache": bypass.headers.get("x-cache"),
                "bypassed": bypass.headers.get("x-cache") is None,
            },
            "cache_stats": cache_stats,
            "cache_hit_ratio": get_cache().stats().hit_ratio,
            "concurrency": concurrency_results,
            "results": rows,
            "rss_mb": _rss_mb(),
        }

        client.app.dependency_overrides.clear()
        reset_cache()

        if not cache_enabled:
            output["dataset"] = _dataset_size(engine)

    engine.dispose()
    return output


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("stockmate.access").setLevel(logging.WARNING)

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=15)
    parser.add_argument("--warmup", type=int, default=4)
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    payload = run(
        requests_count=max(1, args.requests), warmup=max(0, args.warmup)
    )
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
