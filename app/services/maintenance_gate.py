"""Redis-backed idle maintenance gate for Neon scale-to-zero compatibility (FE-21).

Prevents Celery Beat and /metrics scrapes from opening PostgreSQL sessions
when no pending, queued, processing, or unexpired guest jobs exist.
Fails open (returns True) whenever Redis is unreachable so recovery never
silently disables itself during broker outages.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid

import redis
from redis.exceptions import RedisError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.job_dispatch_outbox import JobDispatchOutbox
from app.models.processing_job import ProcessingJob

logger = logging.getLogger(__name__)

WORK_PENDING_KEY = "bgremove:maintenance:work_pending"
GATE_INITIALIZED_KEY = "bgremove:maintenance:gate_initialized"
LAST_AUDIT_TS_KEY = "bgremove:maintenance:last_db_audit_ts"

_COMPARE_AND_DELETE_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""

_client_lock = threading.Lock()
_redis_client: redis.Redis | None = None


def _get_redis_client() -> redis.Redis | None:
    global _redis_client
    broker_url = settings.EFFECTIVE_CELERY_BROKER_URL
    if not broker_url.lower().startswith(("redis://", "rediss://", "unix://")):
        return None
    if _redis_client is None:
        with _client_lock:
            if _redis_client is None:
                _redis_client = redis.Redis.from_url(
                    broker_url,
                    socket_connect_timeout=1.0,
                    socket_timeout=1.0,
                    decode_responses=True,
                )
    return _redis_client


def reset_maintenance_gate_client() -> None:
    """Reset cached Redis client (used by tests when broker URL changes)."""
    global _redis_client
    with _client_lock:
        _redis_client = None


def mark_maintenance_work_pending() -> None:
    """Signal in Redis that PostgreSQL contains active or pending job state."""
    if not settings.IDLE_MAINTENANCE_GATE_ENABLED:
        return
    client = _get_redis_client()
    if client is None:
        return
    token = uuid.uuid4().hex
    try:
        client.set(WORK_PENDING_KEY, token)
        client.set(GATE_INITIALIZED_KEY, "1")
    except (RedisError, ValueError, OSError) as exc:
        logger.debug("Could not set maintenance work-pending key: %s", type(exc).__name__)


def capture_maintenance_gate_token() -> str | None:
    """Capture the current work-pending token before scanning PostgreSQL."""
    if not settings.IDLE_MAINTENANCE_GATE_ENABLED:
        return None
    client = _get_redis_client()
    if client is None:
        return None
    try:
        val = client.get(WORK_PENDING_KEY)
        return str(val) if val is not None else None
    except (RedisError, ValueError, OSError) as exc:
        logger.debug("Could not read maintenance gate token: %s", type(exc).__name__)
        return None


def should_run_maintenance_db_check() -> bool:
    """Return True if maintenance or metrics should query PostgreSQL."""
    if not settings.IDLE_MAINTENANCE_GATE_ENABLED:
        return True
    client = _get_redis_client()
    if client is None:
        return True
    try:
        if client.exists(WORK_PENDING_KEY):
            return True
        if not client.exists(GATE_INITIALIZED_KEY):
            logger.info(
                "Redis idle gate marker missing (possible Redis restart or key loss); forcing DB check",
                extra={"event": "maintenance_gate_reinitialized"},
            )
            return True
        safety_interval = int(getattr(settings, "IDLE_OUTBOX_SAFETY_AUDIT_INTERVAL_SECONDS", 0) or 0)
        if safety_interval > 0:
            raw_last_audit = client.get(LAST_AUDIT_TS_KEY)
            if raw_last_audit is None:
                return True
            try:
                if (time.time() - float(raw_last_audit)) >= safety_interval:
                    return True
            except (TypeError, ValueError):
                return True
        return False
    except (RedisError, ValueError, OSError) as exc:
        # Fail open so recovery still runs if Redis is temporarily unavailable.
        logger.debug("Redis idle gate unavailable; failing open to DB check: %s", type(exc).__name__)
        return True


def _compare_and_delete_work_key(client: redis.Redis, expected_token: str) -> bool:
    if hasattr(client, "eval"):
        deleted = client.eval(_COMPARE_AND_DELETE_LUA, 1, WORK_PENDING_KEY, expected_token)
        return bool(deleted)
    current = client.get(WORK_PENDING_KEY)
    if current == expected_token:
        client.delete(WORK_PENDING_KEY)
        return True
    return False


def clear_maintenance_work_if_idle(
    db: Session,
    expected_token: str | None = None,
) -> bool:
    """Clear the Redis work-pending marker atomically when no active/guest jobs remain."""
    if not settings.IDLE_MAINTENANCE_GATE_ENABLED:
        return False
    client = _get_redis_client()
    if client is None:
        return False

    token_before_query = expected_token
    if token_before_query is None:
        try:
            raw = client.get(WORK_PENDING_KEY)
            token_before_query = str(raw) if raw is not None else None
        except (RedisError, ValueError, OSError) as exc:
            logger.debug("Could not read maintenance work-pending token: %s", type(exc).__name__)
            return False

    remaining = db.scalar(
        select(func.count())
        .select_from(ProcessingJob)
        .where(
            or_(
                ProcessingJob.status.in_(("pending", "queued", "processing")),
                and_(
                    ProcessingJob.user_id.is_(None),
                    ProcessingJob.expires_at.is_not(None),
                ),
            )
        )
    )

    if not isinstance(remaining, int) or remaining > 0:
        return False

    pending_outbox = db.scalar(
        select(func.count())
        .select_from(JobDispatchOutbox)
        .where(JobDispatchOutbox.status.in_(("pending", "dispatching")))
    )
    if isinstance(pending_outbox, int) and pending_outbox > 0:
        return False

    try:
        client.set(GATE_INITIALIZED_KEY, "1")
        client.set(LAST_AUDIT_TS_KEY, str(int(time.time())))
        if token_before_query is None:
            return True
        return _compare_and_delete_work_key(client, token_before_query)
    except (RedisError, ValueError, OSError) as exc:
        logger.debug("Could not clear maintenance work-pending key: %s", type(exc).__name__)
        return False
