# BGRemove AI — Application Observability & Monitoring (TASK-MON-01)

This document describes structured logging, request correlation, Prometheus-compatible metrics, liveness/readiness health checks, operational alerts, and privacy-safe frontend diagnostics.

---

## 1. Structured Logging & Privacy Redaction

- **Module:** `app/core/logging.py` (`configure_logging`, `JsonLogFormatter`, `redact_sensitive_text`, `redact_value`)
- **Output:** JSON lines to `stdout` (accessible via `docker compose logs`) with fields:
  - `timestamp` (UTC ISO-8601), `severity`, `logger`, `service` (`bgremove-api` / `bgremove-worker`), `environment`, `message`
  - Correlation fields when active: `request_id`, `job_id`, `task_id`
  - Safe event fields (`event`, `duration_ms`, `queue_wait_ms`, `attempt`, `failure_category`, `model_name`) and `exception_type` / redacted `traceback` on errors.
- **Configuration:**
  - `LOG_LEVEL` (default `INFO`)
  - `LOG_FORMAT` (`json` default, or `text` for local readability)
  - `SERVICE_NAME` (default `bgremove-api`; Celery worker sets `bgremove-worker`)
- **Central Redaction Guarantees:** Redacts `Bearer`/`Basic` credentials, `Authorization`, `Cookie`/`Set-Cookie`, `X-Job-Token`, `access_token`, `refresh_token`, `password`, `secret`, `s3_access_key_id`/`s3_secret_access_key`, signed URL parameters (`X-Amz-Signature`, `token`, etc.), `data:image/...;base64,...`, and email addresses. Raw upload bodies and binary payloads are never logged.

### Docker Log Rotation Recommendation
Configure Docker daemon or Compose logging driver options (`json-file` with `max-size: "50m"` and `max-file: "5"`) on production hosts so container logs do not exhaust disk space.

---

## 2. Request & Job Correlation (`X-Request-ID`)

- **Middleware:** `ObservabilityMiddleware` (`app/core/observability.py`)
- Validates inbound `X-Request-ID` against `^[A-Za-z0-9._-]{1,64}$`; malformed or oversized headers are replaced with a newly generated UUID4.
- Stores `request_id` in `contextvars` for the duration of the request, returns `X-Request-ID` on every HTTP response, and clears context in `finally` to prevent cross-request leakage.
- **API-to-Worker Propagation:** `POST /api/v1/remove-background` passes `headers={"request_id": request_id}` into `process_background_removal.apply_async(...)`. Celery preserves headers across retries; Beat maintenance tasks receive `beat-<task_id>` correlation IDs.

---

## 3. Metrics & Separate-Container Scrape Architecture

Because the FastAPI `api` service and Celery `worker` service run in **separate Docker containers**, Prometheus metrics are split into two dedicated process-local registries (so neither endpoint misrepresents metrics from the other process):

1. **API & Shared Infrastructure Target (`http://api:8000/metrics`):**
   - `bgremove_http_requests_total{method,route,status_code}` (Counter)
   - `bgremove_http_request_duration_seconds{method,route}` (Histogram)
   - `bgremove_http_errors_total{method,route,status_code}` (Counter)
   - `bgremove_jobs_created_total{model_name,caller_type}` (Counter)
   - `bgremove_jobs_processing_current` (Gauge, sampled from PostgreSQL)
   - `bgremove_queue_depth` (Gauge, sampled from Redis `LLEN`)
   - `bgremove_oldest_queued_job_age_seconds` (Gauge, sampled from PostgreSQL)
   - `bgremove_db_pool_size`, `bgremove_db_pool_checked_out`, `bgremove_db_errors_total`
   - `bgremove_redis_up`, `bgremove_redis_memory_used_bytes`, `bgremove_redis_connected_clients`, `bgremove_redis_evicted_keys_total`
   - `bgremove_storage_errors_total`, `bgremove_storage_disk_free_bytes`, `bgremove_storage_disk_total_bytes`
2. **Celery Worker Target (`http://worker:9100/metrics`, internal `bgremove_net` only):**
   - Controlled by `WORKER_METRICS_ENABLED` (default `true`), `WORKER_METRICS_HOST` (`0.0.0.0`), `WORKER_METRICS_PORT` (`9100`).
   - `bgremove_worker_up` (Gauge, `1.0` when worker metrics server/process is active)
   - `bgremove_worker_last_heartbeat_timestamp_seconds` (Gauge, Unix timestamp)
   - `bgremove_worker_jobs_processing_current` (Gauge, process-local active jobs)
   - `bgremove_jobs_completed_total{model_name,outcome}` (Counter; `outcome` is `completed` or `failed` — retries do not increment terminal failures)
   - `bgremove_jobs_retried_total{model_name}` (Counter)
   - `bgremove_job_queue_wait_seconds{model_name}` (Histogram)
   - `bgremove_job_processing_duration_seconds{model_name}` (Histogram)
   - `bgremove_job_total_duration_seconds{model_name}` (Histogram)

> **Restart & Multiprocess Semantics:** Counters and histograms reset when a container restarts (Prometheus `rate()` / `increase()` handles counter resets). A future Prometheus collector must scrape **both** `api:8000/metrics` and `worker:9100/metrics`.

### Metrics Endpoint Security
- `METRICS_ENABLED`: Set `false` to disable API `/metrics` (`404`).
- `METRICS_AUTH_TOKEN`:
  - **Unset (`None`):** Allows unauthenticated scraping on internal networks (intended for local dev or private Compose networks).
  - **Non-empty string:** Requires `Authorization: Bearer <token>` using constant-time `hmac.compare_digest`.
  - **Explicit empty or whitespace string (`""` / `"   "`):** Rejected at `Settings` validation and fails closed (`503`) at runtime — never treated as unauthenticated.
- Neither `api:8000/metrics` nor `worker:9100/metrics` is proxied through `frontend` Nginx or published on public production host ports.

---

## 4. Liveness vs Readiness Health Checks

| Endpoint | Semantics | Checks & Timeouts |
|---|---|---|
| `GET /health` | **Liveness** | Process alive (`200 {"status": "healthy"}`). Does not query DB/Redis or load AI models. |
| `GET /ready` | **Readiness** | PostgreSQL (`SELECT 1` with `1500ms` `SET LOCAL statement_timeout` and `2.0s` application timeout), Redis (`PING` with `1.5s` connect/socket timeout), and Storage (`check_readiness()`). Returns `200` or `503` without leaking credentials/paths. |

### Storage Readiness Semantics
- **Local storage (`STORAGE_BACKEND=local`):** Non-destructive check verifying `STORAGE_ROOT` exists, is a directory, and passes `os.access(..., R_OK | W_OK | X_OK)` (no recursive scans or probe files).
- **S3 / Cloudflare R2 (`STORAGE_BACKEND=s3`):** Executes `HeadBucket` with the configured short botocore timeouts. **Note:** `HeadBucket` proves bucket metadata reachability and existence, not full `PutObject`/`GetObject` write/read authorization.

---

## 5. Recommended Operational Alerts

| Signal | Severity | Suggested Initial Threshold |
|---|---|---|
| API `5xx` rate (`bgremove_http_errors_total`) | Critical | > 1% of requests over 5m |
| API `p95` latency (`bgremove_http_request_duration_seconds`) | Warning | > 2s for non-upload routes over 5m |
| `/ready` returning `503` | Critical | >= 2 consecutive checks |
| Worker `inspect ping` failure | Critical | No healthy worker for > 2m |
| Queue depth / oldest queued job age | Warning | `bgremove_queue_depth > 20` or `oldest_queued_job_age_seconds > 300` |
| Redis down or evicted keys > 0 | Critical | `bgremove_redis_up == 0` or `bgremove_redis_evicted_keys_total > 0` |
| Disk usage on storage/DB/models | Warning / Critical | > 80% Warning, > 90% Critical |

---

## 6. Known Limitations
- Application telemetry (`/metrics`, structured JSON logs, `/health`, `/ready`, `X-Request-ID`) is implemented and locally tested, while hosted Prometheus/Grafana dashboards, log-collector pipelines, and external alert delivery remain deferred to infrastructure provisioning (`TASK-OPS-05`).
- Host-level CPU/RAM metrics require a host/container exporter (such as `cAdvisor` or `node_exporter`) when deployed.
