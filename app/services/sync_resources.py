"""Lấy số liệu tài nguyên thật bằng stdlib (ADMIN05C — không thêm psutil).

Dùng cho heartbeat của Sync Worker/Collector để Admin thấy CPU/RAM/disk/load
trên trang Quản lý VPS/Worker. Thiếu thông tin ⇒ trả ``None`` (không bịa số).
"""

from __future__ import annotations

import os
import shutil
from typing import Any


def _memory() -> tuple[int | None, int | None, float | None]:
    """(đã dùng, tổng, %đã dùng) — đọc ``/proc/meminfo`` trên Linux."""
    try:
        values: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                parts = line.split(":")
                if len(parts) != 2:
                    continue
                key = parts[0].strip()
                raw = parts[1].strip().split()[0]
                if raw.isdigit():
                    values[key] = int(raw) * 1024
        total = values.get("MemTotal")
        available = values.get("MemAvailable")
        if total and available is not None:
            used = max(0, total - available)
            percent = round(used * 100.0 / total, 2) if total else None
            return used, total, percent
    except (OSError, ValueError):
        pass
    return None, None, None


def _disk(path: str = "/") -> tuple[float | None, int | None, int | None]:
    try:
        usage = shutil.disk_usage(path)
        percent = round(usage.used * 100.0 / usage.total, 2) if usage.total else None
        return percent, int(usage.free), int(usage.total)
    except (OSError, ValueError):
        return None, None, None


def _cpu_percent() -> float | None:
    """Ước lượng tải CPU từ load average (1 phút) / số core — không bịa khi thiếu."""
    try:
        load1 = os.getloadavg()[0]
    except (AttributeError, OSError):
        return None
    cores = os.cpu_count() or 1
    return round(min(100.0, load1 * 100.0 / max(1, cores)), 2)


def system_resources(disk_path: str = "/") -> dict[str, Any]:
    """Số liệu tài nguyên hiện tại của máy đang chạy worker."""
    mem_used, mem_total, mem_percent = _memory()
    disk_percent, disk_free, disk_total = _disk(disk_path)
    load1 = None
    try:
        load1 = round(float(os.getloadavg()[0]), 2)
    except (AttributeError, OSError):
        load1 = None
    return {
        "cpu_percent": _cpu_percent(),
        "memory_percent": mem_percent,
        "mem_used_bytes": mem_used,
        "mem_total_bytes": mem_total,
        "disk_percent": disk_percent,
        "disk_free_bytes": disk_free,
        "disk_total_bytes": disk_total,
        "load_avg_1m": load1,
    }


def platform_label() -> str:
    """Nhãn hệ điều hành ngắn (vd. ``linux-x86_64``)."""
    return f"{os.name}-{os.uname().machine if hasattr(os, 'uname') else 'unknown'}"[:32]


__all__ = ["platform_label", "system_resources"]
