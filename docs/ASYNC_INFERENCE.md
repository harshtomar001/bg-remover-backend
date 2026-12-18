# Asynchronous AI Inference Architecture (Celery + Redis)

BGRemove AI processes image background removal asynchronously so the FastAPI API remains responsive and never executes heavy PyTorch inference inside web request handlers.

---

## Architecture Overview

1. **Client (`POST /api/v1/remove-background`)**: Uploads an image (max 15 MB, max 4096×4096 px, JPEG/PNG/WebP).
2. **FastAPI API**: Validates the file, stages input bytes to storage, creates a durable `processing_jobs` row in PostgreSQL, enqueues a Celery task (`app.worker.tasks.process_background_removal`) to Redis, and returns `202 Accepted` with `job_id`, `status: "queued"`, and (for guests) a one-time `access_token`.
3. **Celery Worker**: Consumes the `job_id` from Redis (`bg_removal` queue), loads the AI model once per worker process, runs inference, persists the transparent PNG (creating an `Image` history record for authenticated users), and updates `processing_jobs.status` to `completed` (or `failed`).
4. **Polling & Result**: Client polls `GET /api/v1/jobs/{job_id}` until `completed` and downloads the PNG from `GET /api/v1/jobs/{job_id}/result`.

---

## Startup Commands

### 1. Start PostgreSQL and Redis (Docker Compose)

```powershell
cd bg_remover_backend
docker compose up -d
```

Redis database allocation:
- DB `0`: Celery broker (`CELERY_BROKER_DB=0`)
- DB `1`: Celery result backend (`CELERY_RESULT_DB=1`)
- DB `2`: SlowAPI rate limiting (`RATE_LIMIT_REDIS_DB=2`, optional in production via `RATE_LIMIT_STORAGE_URI=redis://localhost:6379/2`)

### 2. Apply Database Migrations

```powershell
cd bg_remover_backend
.\.venv-ai\Scripts\alembic.exe upgrade head
```

### 3. Start FastAPI API Server

```powershell
cd bg_remover_backend
.\.venv-ai\Scripts\python.exe -m uvicorn app.main:app --reload
```

### 4. Start Celery Worker

**Windows (Development):**
```powershell
cd bg_remover_backend
.\.venv-ai\Scripts\celery.exe -A app.worker.celery_app worker --loglevel=info --pool=solo -Q bg_removal
```

**Linux (Production):**
```bash
celery -A app.worker.celery_app worker --loglevel=info --pool=prefork --concurrency=1 -Q bg_removal
```

> **Concurrency Note:** Each worker process loads the AI segmentation model (~1–4 GB RAM). Keep `--concurrency=1` unless the host has sufficient RAM/VRAM for multiple concurrent model replicas.

### 5. Start Celery Beat (Periodic Maintenance Scheduler)

Run Celery Beat as a **separate process** from FastAPI and the Celery worker:

**Windows (Development):**
```powershell
cd bg_remover_backend
.\.venv-ai\Scripts\celery.exe -A app.worker.celery_app beat --loglevel=info
```

**Linux (Production):**
```bash
celery -A app.worker.celery_app beat --loglevel=info
```

> **Single-Scheduler Rule:** Run **exactly one** Celery Beat instance per deployment. Running multiple Beat instances against the same Redis broker will enqueue duplicate `recover_stale_jobs_task` and `cleanup_expired_guest_jobs_task` runs. Do not start Beat inside FastAPI.

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `REDIS_HOST` | `localhost` | Redis server hostname |
| `REDIS_PORT` | `6379` | Redis server port |
| `REDIS_PASSWORD` | `None` | Optional Redis password |
| `CELERY_BROKER_DB` | `0` | Redis DB for Celery broker |
| `CELERY_RESULT_DB` | `1` | Redis DB for Celery results |
| `CELERY_BROKER_URL` | Derived | Full Celery broker URL override |
| `CELERY_RESULT_BACKEND` | Derived | Full Celery result backend URL override |
| `CELERY_TASK_DEFAULT_QUEUE` | `bg_removal` | Celery queue name |
| `CELERY_WORKER_CONCURRENCY` | `1` | Worker concurrency |
| `CELERY_TASK_TIME_LIMIT_SECONDS` | `300` | Hard task timeout |
| `CELERY_TASK_SOFT_TIME_LIMIT_SECONDS` | `240` | Soft task timeout |
| `CELERY_RESULT_EXPIRES_SECONDS` | `3600` | Redis result expiration |
| `DEFAULT_REMOVAL_MODEL` | `inspyrenet` | Default model ID (`inspyrenet`, `birefnet`, or `birefnet_hr`) |
| `AI_DEVICE` | `auto` | Compute device mode (`auto`, `cpu`, or `cuda`) |
| `WORKER_PRELOAD_MODEL` | `True` | Preload `DEFAULT_REMOVAL_MODEL` on worker startup |
| `GUEST_JOB_EXPIRE_MINUTES` | `60` | Expiration window for guest jobs/results |
| `STALE_JOB_TIMEOUT_SECONDS` | `600` | Timeout before stuck `processing` jobs are marked `failed` |
| `STALE_JOB_RECOVERY_INTERVAL_SECONDS` | `300` | Celery Beat interval for stale-job recovery (5 minutes) |
| `GUEST_CLEANUP_INTERVAL_SECONDS` | `900` | Celery Beat interval for expired guest cleanup (15 minutes) |
| `CELERY_BEAT_TIMEZONE` | `UTC` | Timezone used by Celery Beat schedule |

---

## Job Lifecycle & Failure Recovery

- **States:** `pending` -> `queued` -> `processing` -> `completed` | `failed`
- **Guest Security:** Guest jobs generate a 32-byte random `access_token` returned only on submission; only its SHA-256 hash is stored in `processing_jobs.access_token_hash`. Status and result requests require `X-Job-Token`.
- **Guest Expiration:** Guest jobs expire after `GUEST_JOB_EXPIRE_MINUTES` (default 60 minutes). Expired results return HTTP `410 Gone`, and `cleanup_expired_guest_jobs(db)` removes expired records and files.
- **Stale Job Recovery:** `recover_stale_processing_jobs(db)` marks jobs stuck in `processing` beyond `STALE_JOB_TIMEOUT_SECONDS` as `failed` so crashed workers do not leave jobs stuck indefinitely.

---

## Model Selection & Device Configuration (CPU / CUDA)

### Model Selection API

`POST /api/v1/remove-background` accepts an optional `?model=` query parameter:
- `inspyrenet` (default)
- `birefnet`
- `birefnet_hr`

Invalid model identifiers return `422 Unprocessable Entity` before staging or enqueuing. The selected `model_name` is persisted on `processing_jobs` so the Celery worker and any retries always execute with the exact model selected at submission.

### Device Selection (`AI_DEVICE`)

- `AI_DEVICE=auto` (default): Uses `cuda:0` when `torch.cuda.is_available()` is true, otherwise falls back to `cpu`.
- `AI_DEVICE=cpu`: Forces CPU execution even if CUDA is available.
- `AI_DEVICE=cuda`: Requires CUDA availability and raises `DeviceConfigurationError` during worker initialization if CUDA is unavailable.

### Model-Specific Device Handling & Worker Memory

- **InSPyReNet (`transparent-background`):** Receives `device="cuda:0"` or `"cpu"` in `Remover(...)` and runs inside `torch.inference_mode()`.
- **BiRefNet / BiRefNet-HR:** Loads weights and moves both the model and input tensors to `resolve_torch_device()`, returning the predicted alpha mask to CPU.
- **Worker Model Switching:** `get_or_load_model()` caches one active model per worker process. When a job requests a different model, the previous model is unloaded (`unload_model()`, `gc.collect()`, and `torch.cuda.empty_cache()` when CUDA is active) before loading the requested model.

### CUDA Runtime Requirements

The local development environment uses CPU-only PyTorch (`2.5.1+cpu`). To enable GPU inference in production, install CUDA-enabled PyTorch/torchvision wheels matching the host NVIDIA driver and CUDA runtime (e.g., CUDA 12.1 / 12.4) and set `AI_DEVICE=auto` or `AI_DEVICE=cuda` on the worker.

### Benchmarking

Run models sequentially (never concurrently in the same process) via:

```powershell
cd bg_remover_backend
.\.venv-ai\Scripts\python.exe scripts\benchmark_models.py --models inspyrenet --image mock_images\test_input.png
```

---

## Durable Queued-Job Reconciliation & Atomic Worker Claims (`TASK-AI-01-C3`)

PostgreSQL (`processing_jobs`) is the authoritative source of job state; Redis/Valkey acts only as the transport and transient result backend.

### Job State Transitions

- `pending -> queued`: `mark_job_queued()` sets `status='queued'`, `celery_task_id`, and `last_enqueued_at=now`.
- `queued -> processing`: `claim_queued_job_for_processing()` executes an atomic conditional `UPDATE ... WHERE id=:id AND status='queued' AND (expires_at IS NULL OR expires_at > :now) RETURNING attempts`, incrementing `attempts` and setting `started_at`.
- `processing -> completed`: `complete_claimed_job()` executes a fenced `UPDATE ... WHERE id=:id AND status='processing' AND attempts=:claimed_attempt`.
- `processing -> failed`: `fail_claimed_job()` or `recover_stale_processing_jobs()` (for jobs exceeding `STALE_JOB_TIMEOUT_SECONDS`).
- `processing -> queued` (retry): `requeue_claimed_job_for_retry()` resets `status='queued'` and sets `last_enqueued_at = now + countdown` before raising `self.retry(...)`.

### Queued-Job Reconciliation Eligibility

Celery Beat runs `app.worker.tasks.reconcile_stale_queued_jobs_task` every `QUEUED_JOB_RECONCILE_INTERVAL_SECONDS` (default `60s`):
- Queries at most `QUEUED_JOB_RECONCILE_BATCH_SIZE` (default `50`) rows where `status='queued'`, not expired, and `last_enqueued_at <= now - QUEUED_JOB_RECONCILE_GRACE_SECONDS` (default `120s`, falling back to `created_at` when `last_enqueued_at IS NULL`).
- Atomically advances `last_enqueued_at=now` and commits **before** calling `apply_async` so no database lock is held during broker network I/O and overlapping Beat runs cannot double-publish.
- Broker publication failures log safely and leave `status='queued'` so the job is retried on a subsequent grace cycle rather than falsely failing.

### Duplicate Delivery, Crash Recovery & Known Limitations

- **Duplicate Delivery:** If a task is delivered twice or raced with reconciliation, only the worker whose atomic `claim_queued_job_for_processing()` succeeds runs inference; the second delivery receives `None` and exits without loading the image or model.
- **Stale Worker Fencing:** If Worker A stalls past `STALE_JOB_TIMEOUT_SECONDS` and `recover_stale_processing_jobs()` marks the job `failed`, Worker A's later fenced `UPDATE (... WHERE status='processing' AND attempts=1)` affects `0` rows and cannot overwrite the recovered state.
- **Known Limitations:** Live Valkey broker-loss restarts and multi-container Docker `--pool=prefork` runs are not executed in the unit test suite; unit tests validate concurrency and recovery against SQLite transactions and mocked Celery/model layers.
