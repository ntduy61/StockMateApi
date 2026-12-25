"""Data Provider Adapter — kiến trúc đa nguồn dữ liệu (ADMIN05B.6).

Export gọn để service/engine dùng:
``from app.services.data_providers import ItemOutcome, get_provider``.
"""

from app.services.data_providers.base import (
    BaseDataProvider,
    ItemOutcome,
    ProviderError,
)
from app.services.data_providers.registry import (
    get_provider,
    implemented_codes,
    list_providers,
    register_provider,
    reset_registry,
    unregister_provider,
)

__all__ = [
    "BaseDataProvider",
    "ItemOutcome",
    "ProviderError",
    "get_provider",
    "implemented_codes",
    "list_providers",
    "register_provider",
    "reset_registry",
    "unregister_provider",
]
