from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from contextlib import asynccontextmanager
import hmac
import logging

from fastapi import FastAPI, Header, HTTPException, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST
import redis
from slowapi.errors import RateLimitExceeded
from sqlalchemy import text

from app.api.routes.remove_background import router as remove_background_router
from app.api.routes.jobs import router as jobs_router
from app.api.routes.auth import router as auth_router
from app.api.routes.users import router as users_router
from app.api.routes.images import router as images_router
from app.core.config import settings
from app.core.logging import configure_logging
from app.core.metrics import render_prometheus_metrics
from app.core.observability import ObservabilityMiddleware
from app.core.rate_limiter import limiter, rate_limit_exceeded_handler
from app.core.security_headers import install_security_headers
from app.db.database import SessionLocal
from app.services.image_storage_service import get_storage
from app.services.local_storage import LocalFilesystemStorage

configure_logging(service_name=settings.SERVICE_NAME)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting AI Background Remover API server", extra={"event": "api_startup"})
    yield
    logger.info("Shutting down AI Background Remover API server", extra={"event": "api_shutdown"})


app = FastAPI(
    title="AI Background Remover API",
    description="Backend API for AI-powered background removal.",
    version="0.1.0",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.FRONTEND_ORIGIN_LIST,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Image-ID", "X-Request-ID"],
)
app.add_middleware(ObservabilityMiddleware)

# Register at the outer ASGI boundary so security headers are applied to
# CORS responses, exception handlers, and ServerErrorMiddleware 500 responses.
install_security_headers(app)


@app.get("/")
def home():
    return {
        "message": "AI Background Remover backend is running!"
    }


@app.get("/health")
def health_check():
    """Lightweight process liveness probe (does not query DB/Redis or load AI models)."""
    return {
        "status": "healthy"
    }


def _check_database_readiness(timeout_seconds: float = 2.0) -> str:
    """Run a bounded PostgreSQL readiness check without hanging the health endpoint."""
    def _probe() -> None:
        db = None
        try:
            db = SessionLocal()
            bind = getattr(db, "bind", None)
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            if dialect_name == "postgresql":
                db.execute(text("SET LOCAL statement_timeout = '1500ms'"))
            db.execute(text("SELECT 1"))
        finally:
            if db is not None:
                db.close()

    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_probe)
    try:
        future.result(timeout=timeout_seconds)
        return "ok"
    except FuturesTimeoutError:
        return "unavailable"
    except Exception:
        return "unavailable"
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


@app.get("/ready")
def readiness_check():
    """Readiness probe verifying PostgreSQL, Redis, and storage availability."""
    checks: dict[str, str] = {}
    checks["database"] = _check_database_readiness(timeout_seconds=2.0)

    redis_client = None
    try:
        redis_client = redis.Redis.from_url(
            settings.EFFECTIVE_CELERY_BROKER_URL,
            socket_connect_timeout=1.5,
            socket_timeout=1.5,
        )
        redis_client.ping()
        checks["redis"] = "ok"
    except Exception:
        checks["redis"] = "unavailable"
    finally:
        if redis_client is not None:
            redis_client.close()

    try:
        get_storage().check_readiness()
        checks["storage"] = "ok"
    except Exception:
        checks["storage"] = "unavailable"

    all_ok = all(value == "ok" for value in checks.values())
    if not all_ok:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "not_ready", "checks": checks},
        )
    return {"status": "ready", "checks": checks}


@app.get("/metrics", include_in_schema=False)
def metrics_endpoint(authorization: str | None = Header(default=None)):
    """Prometheus-compatible operational metrics endpoint."""
    if not settings.METRICS_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")

    if settings.METRICS_AUTH_TOKEN is not None:
        if not settings.METRICS_AUTH_TOKEN.strip():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Metrics authentication is misconfigured.",
            )
        expected = f"Bearer {settings.METRICS_AUTH_TOKEN}"
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized.",
            )

    payload = render_prometheus_metrics()
    return Response(content=payload, media_type=CONTENT_TYPE_LATEST)


app.include_router(
    remove_background_router,
    prefix="/api/v1",
    tags=["Background Removal"],
)
app.include_router(
    jobs_router,
    prefix="/api/v1",
    tags=["Jobs"],
)

app.include_router(auth_router)
app.include_router(users_router)
app.include_router(images_router)
