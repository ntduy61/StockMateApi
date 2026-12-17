"""Kiểm tra tĩnh source mobile (Phase 02B) — không cần thiết bị/emulator.

Các bất biến bảo mật được kiểm tra tự động:
- Token dùng SecureStore, có migration từ AsyncStorage.
- Axios single-flight refresh + bỏ kết quả refresh khi logout (generation).
- Không refresh cho endpoint login/refresh/logout.
- Push được unregister trước khi logout.
"""

from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
MOBILE = API_DIR.parent / "StockMate"


def _read(rel: str) -> str:
    return (MOBILE / rel).read_text(encoding="utf-8")


def test_token_storage_uses_secure_store():
    wrapper = _read("src/services/tokenStorage.ts")
    core = _read("src/services/tokenStorageCore.ts")
    assert "expo-secure-store" in wrapper
    assert "secure: SecureStore" in wrapper
    assert "secure.setItemAsync" in core
    assert "secure.getItemAsync" in core


def test_token_storage_migrates_legacy_asyncstorage():
    source = _read("src/services/tokenStorageCore.ts")
    assert "stockmate_access_token" in source  # khoá cũ
    # Chỉ xoá khoá cũ sau khi lưu SecureStore thành công.
    save_index = source.index("const saved = await secureSet(TOKEN_KEYS.access, legacy)")
    remove_index = source.index(
        "asyncStorage.removeItem(TOKEN_KEYS.legacyAccess)", save_index
    )
    assert save_index < remove_index


def test_token_storage_has_no_plain_token_logging():
    source = _read("src/services/tokenStorage.ts") + _read(
        "src/services/tokenStorageCore.ts"
    )
    # Không log giá trị token trực tiếp.
    assert "console.log(ACCESS_KEY" not in source
    assert "console.log(token)" not in source


def test_api_single_flight_refresh():
    source = _read("src/services/apiCore.ts")
    assert "refreshPromise" in source
    assert "performRefresh" in source
    # Chỉ tạo 1 refresh promise cho các request đồng thời.
    assert "if (!refreshPromise)" in source


def test_api_does_not_refresh_auth_endpoints():
    source = _read("src/services/apiCore.ts")
    for path in ("/api/auth/login", "/api/auth/refresh", "/api/auth/logout"):
        assert path in source


def test_api_discards_refresh_after_logout():
    source = _read("src/services/apiCore.ts")
    assert "sessionGeneration" in source
    assert "invalidateSession" in source
    assert "generation !== sessionGeneration" in source


def test_push_unregistered_before_server_logout_in_app():
    source = _read("App.tsx")
    unregister_index = source.index("await unregisterPushNotifications()")
    logout_index = source.index("await apiLogout(refreshToken)")
    assert unregister_index < logout_index


def test_push_service_persists_and_unregisters_token():
    source = _read("src/services/pushService.ts")
    assert "savePushToken" in source
    assert "unregisterPushNotifications" in source
    assert "setPendingPushUnregister" in source
    # Không log token thô.
    assert 'console.log("[PUSH]", ...args)' in source  # chỉ log qua debugLog
    assert "tokenResult.data" in source


def test_mobile_price_unit_helper_prevents_double_multiply():
    source = _read("src/utils/priceUnits.ts")
    assert "preferVnd" in source
    assert "thousand_vnd" in source
    # Ưu tiên field VNĐ trước khi fallback legacy.
    assert source.index("const direct = priceToVnd(vndValue") < source.index(
        "return priceToVnd(legacyValue"
    )
    assert "THOUSAND_VND = 1000" in source


def test_mobile_screens_use_explicit_price_units():
    # StockDetail vẫn dùng realtime có field *_vnd (Phase 02D/02E).
    detail = _read("src/screens/details/StockDetailScreen.tsx")
    assert "preferVnd(" in detail
    assert "realtime_price_vnd" in detail
    assert "realtimePrice * 1000" not in detail

    # Phase 04: Home/Market/Watchlist lấy giá từ bảng giá & bản đồ nhiệt
    # (đơn vị nghìn VNĐ) ⇒ phải quy đổi đúng MỘT lần qua helper thuần.
    for rel in (
        "src/screens/home/HomeScreen.tsx",
        "src/screens/market/MarketScreen.tsx",
        "src/screens/watchlist/WatchlistScreen.tsx",
    ):
        source = _read(rel)
        assert "boardPriceToVnd(" in source
        assert "Price * 1000" not in source


def test_mobile_api_maps_pdf_errors():
    source = _read("src/services/apiCore.ts")
    for status in ("413", "429", "503"):
        assert f"case {status}:" in source
    assert "timeoutMs = 20000" in source
    assert "refreshTimeoutMs = 20000" in source


def test_account_screen_has_delete_and_logout_all():
    source = _read("src/screens/account/AccountScreen.tsx")
    assert "Xóa tài khoản" in source
    assert "Đăng xuất tất cả thiết bị" in source
    assert "Cập nhật hồ sơ" in source


def test_delete_account_screen_has_guardrails():
    source = _read("src/screens/account/DeleteAccountScreen.tsx")
    assert "onAccountDeleted" in source
    assert "loading" in source
    assert "setError" in source
    assert "KHÔNG THỂ hoàn tác" in source


# --------------------------------------------- Phase 02E: EPS & chart đơn vị
def test_mobile_eps_uses_explicit_unit_helper():
    detail = _read("src/screens/details/StockDetailScreen.tsx")
    helper = _read("src/utils/priceUnits.ts")

    # EPS phải đi qua helper có đơn vị tường minh, không nhân 1000 trực tiếp.
    assert "epsToVnd(" in detail
    assert "value * 1000" not in detail
    assert "epsToVnd" in helper
    # Backend khai báo đơn vị qua unit_notes (hợp đồng chống lệch 1000×).
    assert "unit_notes" in detail


def test_mobile_chart_prefers_vnd_fields():
    detail = _read("src/screens/details/StockDetailScreen.tsx")
    chart = _read("src/services/stockChartService.ts")

    assert "close_price_vnd" in detail
    assert "close_price_vnd" in chart
    assert "preferVnd(" in chart
    # Không nhân thủ công giá lịch sử trong service chart.
    assert "ClosePrice * 1000" not in chart


def test_mobile_data_freshness_separates_cache_and_price_time():
    helper = _read("src/utils/dataFreshness.ts")
    assert "X-Cache-Age" in helper or "x-cache-age" in helper
    assert "thời điểm giá" in helper or "thời điểm dữ liệu" in helper
    # Không dùng tuổi cache làm thời điểm cập nhật giá.
    assert "Bản cache" in helper


def test_price_alert_direction_ui_and_service():
    detail = _read("src/screens/details/StockDetailScreen.tsx")
    service = _read("src/services/priceAlertService.ts")
    assert "PriceAlertDirection" in service
    assert 'direction: PriceAlertDirection = "DOWN"' in service
    assert "Giá tăng tới" in detail
    assert "Giá giảm tới" in detail
    assert "alertDirection" in detail


# --------------------------------------------- Phase 04: API guard & market data
def test_mobile_api_config_guard_blocks_insecure_production():
    core = _read("src/config/apiConfigCore.ts")
    wrapper = _read("src/config/apiConfig.ts")
    script = (MOBILE / "scripts" / "validate-api-config.mjs").read_text(
        encoding="utf-8"
    )

    # Release build luôn là production; production chặn http/loopback/private.
    assert 'environment = "production"' in core
    assert "APP_ENV_IGNORED_IN_RELEASE" in core
    assert "API_URL_INSECURE" in core
    assert "API_URL_LOCAL_HOST" in core
    assert "isLocalOrPrivateHost" in core

    # Runtime fail-fast (không chỉ console.warn) + preflight build exit 1.
    assert "throw new Error" in wrapper
    assert "process.exit(1)" in script


def test_mobile_home_chart_uses_real_index_history_and_shared_cache():
    home = _read("src/screens/home/HomeScreen.tsx")
    chart = _read("src/components/market/MarketIndexChart.tsx")
    service = _read("src/services/marketDataService.ts")
    index_service = _read("src/services/indexHistoryService.ts")

    # Biểu đồ chỉ số lấy từ endpoint lịch sử thật, không random.
    assert "/api/market/index-history" in index_service
    assert "Math.random" not in chart
    assert "fetchIndexHistory(" in chart

    # Home dùng cache TTL dùng chung, không gọi trực tiếp stockApi cho dữ liệu nặng.
    assert "getMarketIndices(" in home
    assert "getMarketMap(" in home
    assert "getStockMarket(" not in home
    assert "getMarketMap(" in service and "getMarketBoard(" in service
