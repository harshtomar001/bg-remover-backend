# BGRemove AI — Celery Worker Reliability, Idempotency & Recovery Operations

## 1. Acknowledgement & Delivery Semantics (`app/worker/celery_app.py`)

- `task_acks_late = True`: Messages are acknowledged only after `process_background_removal` returns (or raises a handled terminal failure), preventing silent job loss if a worker process crashes mid-inference.
- `task_reject_on_worker_lost = True`: If a worker child process dies unexpectedly (`SIGKILL`, OOM kill, container eviction), Celery rejects/requeues the unacknowledged task instead of dropping it.
- `task_acks_on_failure_or_timeout = True`: Handled permanent exceptions (`PermanentJobError`, `DeviceConfigurationError`, `UnidentifiedImageError`, `ValueError`, `SoftTimeLimitExceeded`) mark the job `failed` in PostgreSQL and acknowledge the message so poison-pill inputs do not loop infinitely.
- `worker_prefetch_multiplier = 1` and `CELERY_WORKER_CONCURRENCY = 1`: Each worker reserves at most one task at a time and runs one `InSPyReNet` inference process, preventing memory exhaustion and ensuring fair queue distribution across workers.
- `broker_transport_options`:
  - `visibility_timeout`: `max(3600, CELERY_TASK_TIME_LIMIT_SECONDS * 2)` (default `3600s`) — safely exceeds `task_time_limit` (`300s`) so Redis never redelivers a long-running task while it is still executing.
  - `socket_timeout = 15`, `socket_connect_timeout = 10`, `retry_on_timeout = True`, `health_check_interval = 30`.
  - `broker_connection_retry = True`, `broker_connection_retry_on_startup = True`, `broker_connection_max_retries = None`.

## 2. Idempotency & Atomic Completion (`app/worker/tasks.py`, `app/services/image_service.py`)

- **Claim Ownership (`claim_queued_job_for_processing`):** Atomically transitions `status` from `'queued'` to `'processing'`, increments `attempts`, and sets `started_at`. Duplicate deliveries for `'completed'`, `'processing'`, or `'failed'` jobs are skipped cleanly.
- **Atomic Authenticated Completion:** `save_completed_image(..., image_id=job.id, commit=False)` uses the deterministic `ProcessingJob.id` as `Image.id` and flushes within the same database transaction as `complete_claimed_job(..., commit=False)`. If the attempt was superseded (`complete_claimed_job` returns `False`) or `db.commit()` fails, the transaction rolls back and newly uploaded storage keys are deleted, preventing duplicate `Image` history records.
- **Deterministic Guest Storage:** Guest results write to `guests/{job.id}/processed.png`.

## 3. Timeouts, Recovery & Stuck Jobs

- **Soft / Hard Task Time Limits:** `240s` soft limit / `300s` hard limit (vs `~18.7s` measured `InSPyReNet` CPU inference on `512×512`).
- **Stale Processing Recovery (`STALE_JOB_TIMEOUT_SECONDS = 600`):** Exceeds `2×` the hard task time limit (`300s`) so healthy jobs are never prematurely failed. `recover_stale_processing_jobs` marks jobs stuck in `'processing'` beyond `600s` as `'failed'`.
- **Queued Job & Outbox Reconciliation:** `reconcile_stale_queued_jobs_task` dispatches pending `JobDispatchOutbox` rows and republishes stranded `'queued'` jobs (e.g. after Redis restart or `self.retry` broker failure) beyond `QUEUED_JOB_RECONCILE_GRACE_SECONDS = 120`.

## 4. Redis & Upstash Compatibility Notes

- `REDIS_SSL=true` constructs `rediss://...?ssl_cert_reqs=CERT_REQUIRED`.
- **Important Upstash Limitation:** Current configuration allocates Redis DB `0` (Celery broker), DB `1` (Celery results), and DB `2` (SlowAPI). Managed providers that restrict `SELECT` to DB `0` (such as Upstash Redis) require explicit `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, and `RATE_LIMIT_STORAGE_URI` overrides targeting DB `0` (with key prefixes) before switching away from standard Redis/Valkey.

## 5. Graceful Shutdown, SIGKILL & Operator Runbook

- **Verified Graceful Shutdown (`SIGTERM`):** Tested against an isolated Docker Compose worker (`FE-41`): when `SIGTERM` is sent during active inference, Celery warm shutdown stops accepting new tasks, completes the in-flight job cleanly, persists the `Image` record and output PNG, acknowledges the task, and exits with code `0`.
- **Verified Abrupt Termination (`SIGKILL`):** Tested against an isolated Docker Compose worker (`FE-41`, exit code `137`): if the worker container is `SIGKILL`ed mid-inference, the unacknowledged message remains in Redis `unacked` / `unacked_index` until `visibility_timeout` (`3600s`) expires, while PostgreSQL retains `status = 'processing'`. Replacement workers skip re-claiming `status = 'processing'` (preventing duplicate execution), and `recover_stale_processing_jobs` transitions the stranded job to `'failed'` after `STALE_JOB_TIMEOUT_SECONDS` (`600s`).
- **Storage Orphan Windows:** Because PostgreSQL transactions cannot atomically include external S3/B2 writes, an abrupt `SIGKILL` between `save_image` and `db.commit()` (or a failed compensating `delete_image` after rollback) can leave an unreferenced object in storage. `cleanup_orphaned_storage_objects` (`app/services/storage_orphan_service.py`, advisory-locked, `3600s` grace window, default dry-run) reconciles these orphans safely.
- **Verified Redis DB 0 Namespace Isolation:** Tested SlowAPI (`LIMITS:*`), Celery broker (`bg_removal`, `_kombu.binding.*`), and Celery result backend (`celery-task-meta-*`) sharing Redis DB `0` with zero key collisions. Live Upstash TLS verification remains owner-dependent.
- **Identifying Stuck Jobs:** Query `processing_jobs` for `status = 'processing'` with `started_at < now() - interval '600 seconds'` or `status = 'queued'` with `last_enqueued_at < now() - interval '120 seconds'`.
- **Safe Recovery:** Ensure the Celery Beat scheduler is running (`recover_stale_jobs_task` / `reconcile_stale_queued_jobs_task`) or invoke `recover_stale_processing_jobs(db)` manually in an administrative shell.
