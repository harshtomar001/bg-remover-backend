# BGRemove AI — Production Deployment Readiness & Runbook (TASK-OPS-04)

> **Assessment Summary:** **Conditionally ready pending specified infrastructure decisions** (hosting provider, TLS domain/proxy, object-storage bucket/credentials, off-host backup target, and real AI model-weight inference verification in the target runtime).

---

## 1. Production Architecture (Provider-Neutral)

```text
Internet
   |
HTTPS / TLS Reverse Proxy (TLS 1.2/1.3, HSTS, X-Forwarded-Proto, client_max_body_size >= 20M)
   |
Frontend Nginx (127.0.0.1:8080, non-root uid=101, SPA + reverse proxy for /api, /auth, /users, /images)
   |
FastAPI API (internal :8000, non-root uid=10001, WORKER_PRELOAD_MODEL=false)
   |                    |
PostgreSQL 16         Redis 7.4 (AOF + noeviction; DB 0 broker, DB 1 results, DB 2 SlowAPI)
   |                    |
Celery Worker (bg_removal queue, --pool=prefork --concurrency=1)
Celery Beat (single scheduler instance: stale-job recovery 300s, guest cleanup 900s)
   |
Persistent Storage (S3 / Cloudflare R2 recommended for production; shared local volume for single-host only)
```

Use `docker-compose.yml` together with `docker-compose.prod.yml`:
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --wait
```
`docker-compose.prod.yml` removes public host ports from `db`, `redis`, and `api`, binds `frontend` to `127.0.0.1:8080`, sets `ENVIRONMENT=production` and `REFRESH_COOKIE_SECURE=true`, and configures Redis with `--appendonly yes --appendfsync everysec --maxmemory-policy noeviction`.

---

## 2. Reverse Proxy, TLS & Security Requirements

- **TLS Termination:** Terminate TLS 1.2/1.3 at an external reverse proxy (Nginx, Caddy, Traefik, or cloud load balancer) in front of `127.0.0.1:8080`. Redirect HTTP (80) to HTTPS (443).
- **Trusted Proxies & HSTS:** FastAPI emits `Strict-Transport-Security: max-age=31536000` only when `ENVIRONMENT=production` **and** the request is verified HTTPS via `TRUSTED_PROXY_IPS`. Set `TRUSTED_PROXY_IPS` to the exact IP/CIDR of your TLS proxy (never `*`).
- **Upload & Timeout Alignment:** Backend enforces a 15 MB upload limit (`413`) and `4096×4096` max dimensions (`400`). Frontend Nginx sets `client_max_body_size 20M` and `proxy_read_timeout 120s`; ensure the outer TLS proxy allows at least `20M` body size and `>= 120s` upstream read timeout.
- **Same-Origin Cookies & CORS:** Frontend Nginx proxies `/api`, `/auth`, `/users`, and `/images` on the same origin, preserving `/auth` refresh cookies (`HttpOnly`, `SameSite=lax`, `REFRESH_COOKIE_SECURE=true` in production). Set `FRONTEND_ORIGINS` to your exact HTTPS origin(s).

---

## 3. Environment & Secret Inventory

Never commit `.env`, pass secrets as Docker `ARG`s, or expose them in `VITE_*` variables.

| Setting | Required | Secret? | Current Default | Production Recommendation |
|---|---|---|---|---|
| `DB_PASSWORD` | Yes | Yes | None | Strong random password; rotate via coordinated DB + env update |
| `JWT_SECRET_KEY` | Yes | Yes | None | >= 32-byte random secret; rotation invalidates active access tokens |
| `GOOGLE_CLIENT_ID` | Optional | No | `None` | Set to Google OAuth Web Client ID if Google Sign-In is enabled |
| `REDIS_PASSWORD` | Recommended | Yes | `None` | Enable strong password if Redis is shared or outside isolated host |
| `ENVIRONMENT` | Yes | No | `development` | `production` |
| `FRONTEND_ORIGINS` | Yes | No | `http://localhost:5173,...` | Exact HTTPS origin(s), e.g. `https://app.example.com` |
| `REFRESH_COOKIE_SECURE` | Yes | No | `false` | `true` (enforced automatically when `ENVIRONMENT=production`) |
| `TRUSTED_PROXY_IPS` | Yes | No | `""` | Exact IP/CIDR of TLS proxy (never `*`) |
| `STORAGE_BACKEND` | Yes | No | `local` | `s3` (AWS S3 or Cloudflare R2) for multi-instance durability |
| `S3_BUCKET` / `S3_REGION` | If `s3` | No | `None` / `us-east-1` | Target private bucket (`auto` region for Cloudflare R2) |
| `S3_ENDPOINT_URL` | If R2/MinIO | No | `None` | `https://<ACCOUNT_ID>.r2.cloudflarestorage.com` for R2 |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | If R2/MinIO/static | Yes | `None` | Omit on AWS when using IAM roles; store in secret manager/env for R2 |
| `DEFAULT_REMOVAL_MODEL` | No | No | `inspyrenet` | `inspyrenet` |
| `AI_DEVICE` | No | No | `auto` | `cpu` on CPU hosts, `cuda` on verified GPU hosts |
| `WORKER_PRELOAD_MODEL` | No | No | `true` | `true` on worker (`false` on API & Beat) |

---

## 4. Storage, Model Cache & Resource Assessment

- **Storage Decision:** `STORAGE_BACKEND=s3` (AWS S3 or Cloudflare R2) is **recommended for production** because local `backend_storage` ties data to a single host and complicates horizontal scaling and off-host backups. Keep buckets private; `delete_user_image()` deletes objects before committing DB deletion, and `cleanup_expired_guest_jobs()` retains job rows if object deletion fails.
- **Model & Cache Persistence:** `worker` mounts `model_weights:/app/models`, `hf_cache:/app/cache/huggingface`, and `torch_cache:/app/cache/torch` owned by `appuser` (`uid=10001`). Pre-stage `InSPyReNet/ckpt_base.pth` in `model_weights` before production launch.
- **Resource Estimates (Unverified in Docker runtime):**
  - `api` / `beat` / `frontend` / `redis`: lightweight (~100–512 MB RAM each).
  - `worker` (`--concurrency=1`): InSPyReNet/BiRefNet inference can peak at **2–5 GB RAM** per worker process (existing audit measured ~4.25 GB for BiRefNet). Keep `--concurrency=1` per worker container until measured on target hardware.
  - Real multi-GB model inference inside the Docker `worker` container remains **unverified** until checkpoints are mounted on target hardware.

---

## 5. PostgreSQL & Redis Persistence, Backup & Restore

- **Authoritative Data:** PostgreSQL holds `users`, `images`, `processing_jobs`, and `refresh_sessions` (`pool_size=5`, `max_overflow=10`, `pool_pre_ping=True`).
- **Ephemeral vs Durable Redis Data:** DB 0 (Celery broker) and DB 1 (results) require `noeviction` + AOF (`--appendonly yes --appendfsync everysec`) so queued jobs are not dropped; DB 2 (SlowAPI counters) is ephemeral.
- **PostgreSQL Backups:** Use `scripts/backup_postgres.ps1` (Windows) or `scripts/backup_postgres.sh` (Linux) to create timestamped `pg_dump -Fc` backups with `.sha256` checksums. Transfer backups off-host and encrypt at rest.
  - **Target RPO / RTO (Recommended):** Daily automated backups (24h RPO) or hourlyWAL/dump (1h RPO); < 30 min RTO for single-node restore.
- **Disposable Restore Validation (Never run against active DB):**
  1. Start a disposable `postgres:16` container or temporary database `bg_remover_restore_test`.
  2. Restore with `pg_restore -U postgres -d bg_remover_restore_test --clean --if-exists <backup.dump>`.
  3. Verify table counts (`users`, `images`, `processing_jobs`) and `alembic current`, then drop the disposable test database.
- **Migrations & Rollback:** Always back up PostgreSQL before running `docker compose run --rm --no-deps api alembic upgrade head`. Prefer **roll-forward** fixes over `alembic downgrade` (downgrades can drop columns/tables and lose data).

---

## 6. Health Checks, Recovery & Monitoring

See [OBSERVABILITY.md](./OBSERVABILITY.md) for structured JSON logging, central redaction, `X-Request-ID` correlation, Prometheus `/metrics`, `/ready` readiness semantics, and alert thresholds.

- **Liveness vs Readiness:** `api` `/health` checks process liveness (`200 {"status":"healthy"}`) without touching DB/Redis/AI models so transient DB blips do not cause restart loops; `GET /ready` checks PostgreSQL, Redis, and storage availability (`200` / `503`). `worker` uses `celery inspect ping`; `beat` disables HTTP healthcheck.
- **Key Metrics & Initial Alert Thresholds (for future `MON` task):**
  - API `5xx` rate > 1% or `/health` non-200
  - `worker` offline (`inspect ping` fails) or `bg_removal` queue depth growing continuously
  - PostgreSQL / Redis connection errors or container restarts > 0
  - Disk usage > 80% on `postgres_data`, `backend_storage`, or `model_weights`
  - Worker RAM > 85% of host/container limit

---

## 7. Deployment, Upgrade & Rollback Runbook

### Initial Deployment
1. Provision Linux host with Docker Engine + Compose v2 and configure firewall (allow 80/443 only; block 5434/6379/8000/8080 externally).
2. Configure TLS reverse proxy forwarding HTTPS to `127.0.0.1:8080`.
3. Create `.env` from `.env.example` with production secrets, `ENVIRONMENT=production`, `TRUSTED_PROXY_IPS`, `FRONTEND_ORIGINS`, and `STORAGE_BACKEND=s3` (if using S3/R2).
4. Build/pull images and start dependencies: `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d db redis`.
5. Run migrations: `docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm --no-deps api alembic upgrade head`.
6. Start full stack: `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --wait`.
7. Verify `/health`, frontend SPA, worker `inspect ping`, Beat logs, and one real end-to-end background-removal job.

### Routine Upgrade & Rollback
- **Upgrade:** Run `backup_postgres.sh` -> pull/build new images -> run `alembic upgrade head` -> `up -d --wait` -> verify health & logs.
- **Rollback:** Deploy previous image tags; if a migration altered schema incompatibly, restore the pre-upgrade PostgreSQL backup rather than blindly running `alembic downgrade`.

---

## 8. Pending Infrastructure Decisions
1. Target hosting provider & host RAM/CPU sizing.
2. Production domain name & TLS certificate automation (Caddy/Certbot/managed LB).
3. Production object-storage provider (`STORAGE_BACKEND=s3` on AWS S3 vs Cloudflare R2) and bucket lifecycle rules.
4. Off-host encrypted backup destination & schedule.
5. Real AI model inference & load verification with mounted `InSPyReNet` / `BiRefNet` checkpoints.
