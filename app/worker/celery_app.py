from celery import Celery

from app.core.config import settings

celery_app = Celery(
    "bg_remover_worker",
    broker=settings.EFFECTIVE_CELERY_BROKER_URL,
    backend=settings.EFFECTIVE_CELERY_RESULT_BACKEND,
    include=["app.worker.tasks"],
)

celery_app.conf.update(
    task_default_queue=settings.CELERY_TASK_DEFAULT_QUEUE,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone=settings.CELERY_BEAT_TIMEZONE,
    enable_utc=True,
    beat_schedule={
        "recover-stale-processing-jobs": {
            "task": "app.worker.tasks.recover_stale_jobs_task",
            "schedule": float(settings.STALE_JOB_RECOVERY_INTERVAL_SECONDS),
        },
        "reconcile-stale-queued-jobs": {
            "task": "app.worker.tasks.reconcile_stale_queued_jobs_task",
            "schedule": float(settings.QUEUED_JOB_RECONCILE_INTERVAL_SECONDS),
        },
        "cleanup-expired-guest-jobs": {
            "task": "app.worker.tasks.cleanup_expired_guest_jobs_task",
            "schedule": float(settings.GUEST_CLEANUP_INTERVAL_SECONDS),
        },
    },
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_acks_on_failure_or_timeout=True,
    worker_prefetch_multiplier=1,
    worker_concurrency=settings.CELERY_WORKER_CONCURRENCY,
    task_time_limit=settings.CELERY_TASK_TIME_LIMIT_SECONDS,
    task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT_SECONDS,
    result_expires=settings.CELERY_RESULT_EXPIRES_SECONDS,
    broker_connection_retry=True,
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=None,
    broker_transport_options={
        "visibility_timeout": max(3600, settings.CELERY_TASK_TIME_LIMIT_SECONDS * 2),
        "socket_timeout": 15,
        "socket_connect_timeout": 10,
        "retry_on_timeout": True,
        "health_check_interval": 30,
    },
    result_backend_transport_options={
        "socket_timeout": 15,
        "socket_connect_timeout": 10,
        "retry_on_timeout": True,
        "health_check_interval": 30,
    },
)
