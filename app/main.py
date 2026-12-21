from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from contextlib import asynccontextmanager
import hmac
import logging

from fastapi import FastAPI, Header, HTTPException, Request, Response, status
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
    app_settings = getattr(app.state, "settings", settings)
    app_settings.validate_production_readiness()
    if app_settings.API_STARTUP_OUTBOX_RECONCILE_ENABLED:
        try:
            from app.services.maintenance_gate import mark_maintenance_work_pending

            mark_maintenance_work_pending()
        except Exception as exc:
            logger.warning(
                "API startup gate signalling skipped: %s",
                type(exc).__name__,
                extra={"event": "api_startup_gate_warning"},
            )
    yield
    logger.info("Shutting down AI Background Remover API server", extra={"event": "api_shutdown"})


def create_app(app_settings=None) -> FastAPI:
    active_settings = app_settings or settings
    docs_enabled = active_settings.API_DOCS_ENABLED
    application = FastAPI(
        title="AI Background Remover API",
        description="Backend API for AI-powered background removal.",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    application.state.settings = active_settings
    application.state.limiter = limiter
    application.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

    application.add_middleware(
        CORSMiddleware,
        allow_origins=active_settings.FRONTEND_ORIGIN_LIST,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Image-ID", "X-Request-ID"],
    )
    application.add_middleware(ObservabilityMiddleware)

    # Register at the outer ASGI boundary so security headers are applied to
    # CORS responses, exception handlers, and ServerErrorMiddleware 500 responses.
    install_security_headers(application)

    application.add_api_route("/", home, methods=["GET"])
    application.add_api_route("/health", health_check, methods=["GET"])
    application.add_api_route("/ready", readiness_check, methods=["GET"])
    application.add_api_route("/metrics", metrics_endpoint, methods=["GET"], include_in_schema=False)

    application.include_router(
        remove_background_router,
        prefix="/api/v1",
        tags=["Background Removal"],
    )
    application.include_router(
        jobs_router,
        prefix="/api/v1",
        tags=["Jobs"],
    )

    application.include_router(auth_router)
    application.include_router(users_router)
    application.include_router(images_router)
    return application


def home():
    return {
        "message": "AI Background Remover backend is running!"
    }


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


def metrics_endpoint(request: Request, authorization: str | None = Header(default=None)):
    """Prometheus-compatible operational metrics endpoint."""
    app_settings = getattr(request.app.state, "settings", settings)
    if not app_settings.METRICS_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")

    if app_settings.IS_PRODUCTION and (
        app_settings.METRICS_AUTH_TOKEN is None or not app_settings.METRICS_AUTH_TOKEN.strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Metrics authentication is required in production.",
        )

    if app_settings.METRICS_AUTH_TOKEN is not None:
        if not app_settings.METRICS_AUTH_TOKEN.strip():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Metrics authentication is misconfigured.",
            )
        expected = f"Bearer {app_settings.METRICS_AUTH_TOKEN}"
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unauthorized.",
            )

    payload = render_prometheus_metrics()
    return Response(content=payload, media_type=CONTENT_TYPE_LATEST)


app = create_app()
