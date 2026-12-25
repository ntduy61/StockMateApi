from fastapi import APIRouter

from app.api.v1.endpoints import (
    health, auth, admin, admin_auth, admin_data, admin_content, admin_sync, admin_data_sync, collector, collector_sync, stocks, prices, financials, valuations, watchlist, sync_logs,
    price_alerts,
    notifications,
    push,news, store, portfolio, market
)
api_router = APIRouter()

api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(admin_auth.router)
api_router.include_router(admin.router)
api_router.include_router(admin_data.router)
api_router.include_router(admin_content.router)
# ADMIN05B: API quản trị Trung tâm đồng bộ (require_admin + audit).
api_router.include_router(admin_sync.router)
# ADMIN05B: Data Sync Management — job engine / lịch / nguồn / chất lượng / worker.
api_router.include_router(admin_data_sync.router)
# ADMIN05A: endpoint riêng cho StockMateCollector (feature flag mặc định TẮT).
api_router.include_router(collector.router)
# ADMIN05C: endpoint job engine cho Remote Sync Worker (cùng HMAC + feature flag).
api_router.include_router(collector_sync.router)
api_router.include_router(stocks.router)
api_router.include_router(market.router)
api_router.include_router(prices.router)
api_router.include_router(financials.router)
api_router.include_router(valuations.router)
api_router.include_router(watchlist.router)
api_router.include_router(sync_logs.router)
api_router.include_router(price_alerts.router)
api_router.include_router(notifications.router)
api_router.include_router(push.router)
api_router.include_router(news.router)
api_router.include_router(store.router)
api_router.include_router(portfolio.router,
    prefix="/api/portfolio",
    tags=["Portfolio"])
