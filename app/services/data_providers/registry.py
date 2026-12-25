"""Sổ đăng ký Data Provider Adapter (ADMIN05B.6).

- Nạp lazy các adapter thật (CafeF, Vnstock). Nguồn chưa tích hợp **không có
  adapter** ⇒ job/source không thể chạy, không fallback sang nguồn chưa có.
- ``register_provider`` cho phép đăng ký adapter bổ sung / adapter giả trong test.
"""

from __future__ import annotations

import threading

from app.services import data_sync_catalog as catalog
from app.services.data_providers.base import BaseDataProvider

_lock = threading.Lock()
_providers: dict[str, BaseDataProvider] = {}
_builtins_loaded = False


def _load_builtins() -> None:
    global _builtins_loaded
    if _builtins_loaded:
        return
    from app.services.data_providers.cafef import CafefProvider
    from app.services.data_providers.vnstock_provider import VnstockProvider

    for provider in (CafefProvider(), VnstockProvider()):
        _providers.setdefault(provider.code, provider)
    _builtins_loaded = True


def register_provider(provider: BaseDataProvider) -> None:
    """Đăng ký / ghi đè adapter theo ``provider.code`` (thread-safe)."""
    with _lock:
        _providers[str(provider.code)] = provider
        globals()["_builtins_loaded"] = True


def unregister_provider(code: str) -> None:
    with _lock:
        _providers.pop(str(code), None)


def reset_registry() -> None:
    """Xoá adapter tuỳ chỉnh + nạp lại adapter mặc định (dùng trong test)."""
    global _builtins_loaded
    with _lock:
        _providers.clear()
        _builtins_loaded = False


def get_provider(code: str) -> BaseDataProvider | None:
    key = str(code or "").strip()
    if not key:
        return None
    with _lock:
        _load_builtins()
        return _providers.get(key)


def list_providers() -> dict[str, BaseDataProvider]:
    with _lock:
        _load_builtins()
        return dict(_providers)


def implemented_codes() -> tuple[str, ...]:
    codes = [
        code
        for code in catalog.PROVIDER_DEFINITIONS
        if catalog.is_implemented_provider(code) and get_provider(code) is not None
    ]
    return tuple(codes)


__all__ = [
    "get_provider",
    "implemented_codes",
    "list_providers",
    "register_provider",
    "reset_registry",
    "unregister_provider",
]
