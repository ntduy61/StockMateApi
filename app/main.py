from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.router import api_router
from app.core.cache_middleware import PublicCacheMiddleware
from app.core.config import get_settings
from app.core.errors import RequestIDMiddleware, install_exception_handlers
from app.core.logging_config import configure_logging
from app.core.security_headers import SecurityHeadersMiddleware

settings = get_settings()

# Logging có cấu trúc (không bật ở môi trường test để không nhiễu pytest).
if settings.APP_ENV != "testing":
    configure_logging(level=settings.LOG_LEVEL, json_logs=settings.LOG_JSON)


#: Ở production tắt /docs, /redoc, /openapi.json để giảm bề mặt tấn công.
_docs_kwargs = (
    {
        "docs_url": "/docs",
        "redoc_url": "/redoc",
        "openapi_url": "/openapi.json",
    }
    if settings.ENABLE_DOCS
    else {
        "docs_url": None,
        "redoc_url": None,
        "openapi_url": None,
    }
)

app = FastAPI(
    title="StockMate API",
    version="1.0.0",
    description="API dữ liệu cổ phiếu Việt Nam",
    **_docs_kwargs,
)

# Thứ tự middleware (thêm sau = ngoài cùng):
#   CORS (ngoài cùng) → RequestID → SecurityHeaders → PublicCache → route.
# CORS ngoài cùng để response cache hit vẫn có header CORS cho website.
# SecurityHeaders (TASK 03 — WEB10) thêm X-Content-Type-Options, X-Frame-Options,
# Referrer-Policy, CSP, Cache-Control: no-store cho endpoint cá nhân…
app.add_middleware(PublicCacheMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestIDMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Cache", "X-Cache-Age", "X-Request-ID"],
)

# Handler lỗi tập trung: không trả str(exception)/SQL/traceback cho client.
install_exception_handlers(app)

app.include_router(api_router)


@app.get("/")
def home():
    return {"app": "StockMate API", "version": "1.0.0"}
