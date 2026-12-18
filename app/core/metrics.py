import logging
import shutil
import threading
import time
from datetime import datetime, timezone

import redis
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest, start_http_server
from sqlalchemy import func, select, text

from app.core.config import settings
from app.db.database import SessionLocal, engine
from app.models.processing_job import ProcessingJob
from app.services.image_storage_service import STORAGE_ROOT

logger = logging.getLogger(__name__)

# API & shared infrastructure registry (served on API /metrics)
METRICS_REGISTRY = CollectorRegistry()

# Worker-process registry (served on dedicated internal worker metrics endpoint)
WORKER_METRICS_REGISTRY = CollectorRegistry()

_worker_metrics_lock = threading.Lock()
_worker_metrics_server_started = False
_worker_metrics_httpd = None
_worker_metrics_thread = None

HTTP_REQUESTS_TOTAL = Counter(
    "bgremove_http_requests_total",
    "Total HTTP requests handled by the API.",
    ["method", "route", "status_code"],
    registry=METRICS_REGISTRY,
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "bgremove_http_request_duration_seconds",
    "HTTP request duration in seconds.",
    ["method", "route"],
    registry=METRICS_REGISTRY,
)

HTTP_ERRORS_TOTAL = Counter(
    "bgremove_http_errors_total",
    "Total HTTP 5xx error responses.",
    ["method", "route", "status_code"],
    registry=METRICS_REGISTRY,
)

JOBS_CREATED_TOTAL = Counter(
    "bgremove_jobs_created_total",
    "Total background-removal jobs created.",
    ["model_name", "caller_type"],
    registry=METRICS_REGISTRY,
)

JOBS_COMPLETED_TOTAL = Counter(
    "bgremove_jobs_completed_total",
    "Total background-removal jobs reaching terminal state.",
    ["model_name", "outcome"],
    registry=WORKER_METRICS_REGISTRY,
)

JOBS_RETRIED_TOTAL = Counter(
    "bgremove_jobs_retried_total",
    "Total background-removal job retries.",
    ["model_name"],
    registry=WORKER_METRICS_REGISTRY,
)

WORKER_PROCESSING_CURRENT = Gauge(
    "bgremove_worker_jobs_processing_current",
    "Number of jobs currently executing in this worker process.",
    registry=WORKER_METRICS_REGISTRY,
)

WORKER_UP = Gauge(
    "bgremove_worker_up",
    "Whether the Celery worker process is up (1=up).",
    registry=WORKER_METRICS_REGISTRY,
)

WORKER_HEARTBEAT_TIMESTAMP = Gauge(
    "bgremove_worker_last_heartbeat_timestamp_seconds",
    "Unix timestamp of the last worker lifecycle/job heartbeat.",
    registry=WORKER_METRICS_REGISTRY,
)

JOBS_PROCESSING_CURRENT = Gauge(
    "bgremove_jobs_processing_current",
    "Number of background-removal jobs currently processing (from DB).",
    registry=METRICS_REGISTRY,
)

JOB_QUEUE_WAIT_SECONDS = Histogram(
    "bgremove_job_queue_wait_seconds",
    "Time spent waiting in queue before worker starts processing.",
    ["model_name"],
    registry=WORKER_METRICS_REGISTRY,
)

JOBS_RECONCILED_TOTAL = Counter(
    "bgremove_jobs_reconciled_total",
    "Total queued-job reconciliation outcomes.",
    ["outcome"],
    registry=WORKER_METRICS_REGISTRY,
)

JOB_CLAIM_CONFLICTS_TOTAL = Counter(
    "bgremove_job_claim_conflicts_total",
    "Total worker job claim conflicts or duplicate deliveries ignored.",
    registry=WORKER_METRICS_REGISTRY,
)

RECONCILIATION_RUNS_TOTAL = Counter(
    "bgremove_reconciliation_runs_total",
    "Total queued-job reconciliation runs.",
    ["outcome"],
    registry=WORKER_METRICS_REGISTRY,
)

RECONCILIATION_DURATION_SECONDS = Histogram(
    "bgremove_reconciliation_duration_seconds",
    "Duration of queued-job reconciliation runs in seconds.",
    registry=WORKER_METRICS_REGISTRY,
)

JOB_PROCESSING_DURATION_SECONDS = Histogram(
    "bgremove_job_processing_duration_seconds",
    "Duration of worker inference and persistence.",
    ["model_name"],
    registry=WORKER_METRICS_REGISTRY,
)

JOB_TOTAL_DURATION_SECONDS = Histogram(
    "bgremove_job_total_duration_seconds",
    "End-to-end duration from job creation to completion.",
    ["model_name"],
    registry=WORKER_METRICS_REGISTRY,
)

QUEUE_DEPTH = Gauge(
    "bgremove_queue_depth",
    "Current number of messages in the Celery queue.",
    registry=METRICS_REGISTRY,
)

OLDEST_QUEUED_JOB_AGE_SECONDS = Gauge(
    "bgremove_oldest_queued_job_age_seconds",
    "Age in seconds of the oldest queued job.",
    registry=METRICS_REGISTRY,
)

DB_POOL_SIZE = Gauge(
    "bgremove_db_pool_size",
    "Configured SQLAlchemy connection pool size.",
    registry=METRICS_REGISTRY,
)

DB_POOL_CHECKED_OUT = Gauge(
    "bgremove_db_pool_checked_out",
    "Currently checked-out SQLAlchemy connections.",
    registry=METRICS_REGISTRY,
)

DB_ERRORS_TOTAL = Counter(
    "bgremove_db_errors_total",
    "Database errors observed during metrics or readiness checks.",
    registry=METRICS_REGISTRY,
)

REDIS_UP = Gauge(
    "bgremove_redis_up",
    "Whether Redis is reachable (1=up, 0=down).",
    registry=METRICS_REGISTRY,
)

REDIS_MEMORY_USED_BYTES = Gauge(
    "bgremove_redis_memory_used_bytes",
    "Redis used memory in bytes.",
    registry=METRICS_REGISTRY,
)

REDIS_CONNECTED_CLIENTS = Gauge(
    "bgremove_redis_connected_clients",
    "Number of connected Redis clients.",
    registry=METRICS_REGISTRY,
)

REDIS_EVICTED_KEYS_TOTAL = Gauge(
    "bgremove_redis_evicted_keys_total",
    "Total keys evicted by Redis.",
    registry=METRICS_REGISTRY,
)

STORAGE_ERRORS_TOTAL = Counter(
    "bgremove_storage_errors_total",
    "Storage operation errors.",
    ["operation"],
    registry=METRICS_REGISTRY,
)

STORAGE_DISK_FREE_BYTES = Gauge(
    "bgremove_storage_disk_free_bytes",
    "Free disk bytes on the local storage filesystem.",
    registry=METRICS_REGISTRY,
)

STORAGE_DISK_TOTAL_BYTES = Gauge(
    "bgremove_storage_disk_total_bytes",
    "Total disk bytes on the local storage filesystem.",
    registry=METRICS_REGISTRY,
)


def collect_runtime_metrics() -> None:
    """Safely sample pool, Redis, queue depth, and disk gauges on /metrics scrape."""
    # 1. SQLAlchemy pool metrics
    try:
        pool = engine.pool
        if hasattr(pool, "size"):
            DB_POOL_SIZE.set(float(pool.size()))
        if hasattr(pool, "checkedout"):
            DB_POOL_CHECKED_OUT.set(float(pool.checkedout()))
    except Exception:
        DB_ERRORS_TOTAL.inc()

    # 2. Oldest queued job & active processing count
    db = None
    try:
        db = SessionLocal()
        db.execute(text("SELECT 1"))
        processing_count = db.scalar(
            select(func.count()).select_from(ProcessingJob).where(ProcessingJob.status == "processing")
        ) or 0
        JOBS_PROCESSING_CURRENT.set(float(processing_count))

        oldest_created = db.scalar(
            select(func.min(ProcessingJob.created_at)).where(
                ProcessingJob.status.in_(("pending", "queued"))
            )
        )
        if oldest_created is not None:
            if oldest_created.tzinfo is None:
                oldest_created = oldest_created.replace(tzinfo=timezone.utc)
            age = max(0.0, (datetime.now(timezone.utc) - oldest_created).total_seconds())
            OLDEST_QUEUED_JOB_AGE_SECONDS.set(age)
        else:
            OLDEST_QUEUED_JOB_AGE_SECONDS.set(0.0)
    except Exception:
        DB_ERRORS_TOTAL.inc()
    finally:
        if db is not None:
            db.close()

    # 3. Redis INFO & queue depth
    client = None
    try:
        client = redis.Redis.from_url(
            settings.EFFECTIVE_CELERY_BROKER_URL,
            socket_connect_timeout=1.5,
            socket_timeout=1.5,
        )
        client.ping()
        REDIS_UP.set(1.0)
        info = client.info()
        REDIS_MEMORY_USED_BYTES.set(float(info.get("used_memory", 0)))
        REDIS_CONNECTED_CLIENTS.set(float(info.get("connected_clients", 0)))
        REDIS_EVICTED_KEYS_TOTAL.set(float(info.get("evicted_keys", 0)))
        QUEUE_DEPTH.set(float(client.llen(settings.CELERY_TASK_DEFAULT_QUEUE)))
    except Exception:
        REDIS_UP.set(0.0)
    finally:
        if client is not None:
            client.close()

    # 4. Local storage disk usage (non-recursive statvfs/disk_usage)
    try:
        target = STORAGE_ROOT if STORAGE_ROOT.exists() else STORAGE_ROOT.parent
        usage = shutil.disk_usage(target)
        STORAGE_DISK_FREE_BYTES.set(float(usage.free))
        STORAGE_DISK_TOTAL_BYTES.set(float(usage.total))
    except OSError:
        STORAGE_ERRORS_TOTAL.labels(operation="disk_usage").inc()


def render_prometheus_metrics() -> bytes:
    collect_runtime_metrics()
    return generate_latest(METRICS_REGISTRY)


def render_worker_metrics() -> bytes:
    return generate_latest(WORKER_METRICS_REGISTRY)


def start_worker_metrics_server(
    host: str | None = None,
    port: int | None = None,
) -> bool:
    """Start the worker's dedicated internal Prometheus HTTP server once per process."""
    global _worker_metrics_server_started, _worker_metrics_httpd, _worker_metrics_thread
    if not settings.WORKER_METRICS_ENABLED:
        return False

    bind_host = host or settings.WORKER_METRICS_HOST
    bind_port = port if port is not None else settings.WORKER_METRICS_PORT

    with _worker_metrics_lock:
        if _worker_metrics_server_started:
            return True
        try:
            httpd, thread = start_http_server(
                port=bind_port,
                addr=bind_host,
                registry=WORKER_METRICS_REGISTRY,
            )
            _worker_metrics_httpd = httpd
            _worker_metrics_thread = thread
            WORKER_UP.set(1.0)
            WORKER_HEARTBEAT_TIMESTAMP.set(time.time())
            _worker_metrics_server_started = True
            logger.info(
                "Worker metrics HTTP server started",
                extra={"event": "worker_metrics_started", "port": bind_port},
            )
            return True
        except OSError as exc:
            logger.warning(
                "Failed to start worker metrics HTTP server on port %s: %s",
                bind_port,
                type(exc).__name__,
            )
            return False


def stop_worker_metrics_server() -> None:
    """Stop the worker metrics HTTP server and mark worker unavailable on shutdown."""
    global _worker_metrics_server_started, _worker_metrics_httpd, _worker_metrics_thread
    with _worker_metrics_lock:
        WORKER_UP.set(0.0)
        httpd = _worker_metrics_httpd
        _worker_metrics_httpd = None
        _worker_metrics_thread = None
        _worker_metrics_server_started = False
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
