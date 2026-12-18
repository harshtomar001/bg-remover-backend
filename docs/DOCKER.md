# BGRemove AI — Docker & Full-Stack Compose Deployment (TASK-OPS-01 & TASK-OPS-02)

This document covers building the production Docker images and orchestrating the full **BGRemove AI** stack (`db`, `redis`, `api`, `worker`, `beat`, `frontend`) with Docker Compose.

---

## 1. Architecture Overview

- **`db`** (`postgres:16`): PostgreSQL 16 with persistent volume `postgres_data` and `pg_isready` health check.
- **`redis`** (`redis:7.4-alpine`): Redis with AOF persistence (`redis_data`), DB 0 (Celery broker), DB 1 (Celery results), DB 2 (SlowAPI rate limiting).
- **`api`** (`bgremove-backend:local`): FastAPI + Uvicorn on port `8000` as non-root `appuser` (`WORKER_PRELOAD_MODEL=false`).
- **`worker`** (`bgremove-backend:local`): Celery worker consuming `bg_removal` with `--pool=prefork --concurrency=1`, sharing `backend_storage` with `api` and mounting `hf_cache`, `torch_cache`, and `model_weights`.
- **`beat`** (`bgremove-backend:local`): Single Celery Beat scheduler (`--schedule=/tmp/celerybeat-schedule`) running stale-job recovery (every `300s`) and expired guest cleanup (every `900s`).
- **`frontend`** (`bgremove-frontend:local`): Non-root Nginx (`uid=101`) on port `8080`, serving the React SPA and reverse-proxying `/api/`, `/auth/`, `/users/`, and `/images/` to `http://api:8000`.

---

## 2. Prerequisites & Environment Setup

1. Docker Desktop / Docker Engine with Compose v2 (`docker compose version`).
2. Copy the environment template and set mandatory secrets (`DB_PASSWORD`, `JWT_SECRET_KEY`):

**Windows (PowerShell):**
```powershell
Set-Location "D:\Common Files\bg_remover\bg_remover_backend"
Copy-Item .env.example .env
# Edit .env and set DB_PASSWORD and JWT_SECRET_KEY
```

**Linux (bash):**
```bash
cd /path/to/bg_remover/bg_remover_backend
cp .env.example .env
# Edit .env and set DB_PASSWORD and JWT_SECRET_KEY
```

> **Note:** `docker-compose.yml` automatically overrides `DB_HOST=db`, `DB_PORT=5432`, `REDIS_HOST=redis`, and `REDIS_PORT=6379` inside containers so local host `.env` values (`localhost:5434` / `localhost:6379`) do not break inter-container networking.

---

## 3. Build, Start, and Migrate

### Validate Compose Configuration
```powershell
docker compose config --quiet
```

### Build All Images
```powershell
docker compose build
```

### Start All Services (Wait for Health Checks)
```powershell
docker compose up -d --wait
docker compose ps
```

### Run Database Migrations Safely
Never run migrations concurrently from API, worker, and Beat startup. Run once via `api`:
```powershell
docker compose run --rm --no-deps api alembic upgrade head
docker compose exec api alembic current
```

### Start Without the AI Worker (API & Frontend Testing Only)
```powershell
docker compose up -d db redis api beat frontend
```

---

## 4. Health, Logs, Restart, and Stop Commands

### Check Service Health & Worker Readiness
```powershell
# API health
Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/health   # Windows
curl -fsS http://127.0.0.1:8000/health                            # Linux

# Redis ping
docker compose exec redis redis-cli ping

# Celery worker ping, queues, and registered tasks
docker compose exec worker celery -A app.worker.celery_app inspect ping
docker compose exec worker celery -A app.worker.celery_app inspect active_queues
docker compose exec worker celery -A app.worker.celery_app inspect registered
```

### View Logs
```powershell
docker compose logs -f api
docker compose logs -f worker
docker compose logs -f beat
docker compose logs -f frontend
```

### Restart or Rebuild Individual Services
```powershell
docker compose restart api
docker compose up -d --build frontend
docker compose up -d --build api worker beat
```

### Stop Services Without Deleting Data
> **Never** run `docker compose down -v` in production or on your active development database — `-v` deletes persistent volumes (`postgres_data`, `redis_data`, `backend_storage`).
```powershell
docker compose stop
# Or remove containers while keeping named volumes:
docker compose down
```

---

## 5. Persistent Volumes & Model Weights

| Volume | Mounted Path | Purpose |
|---|---|---|
| `postgres_data` | `/var/lib/postgresql/data` | PostgreSQL 16 database |
| `redis_data` | `/data` | Redis AOF persistence |
| `backend_storage` | `/app/storage` | Shared staged inputs & local outputs (`api` + `worker`) |
| `hf_cache` | `/app/cache/huggingface` | Hugging Face cache (`worker`) |
| `torch_cache` | `/app/cache/torch` | PyTorch cache (`worker`) |
| `model_weights` | `/app/models` | Local checkpoints such as `InSPyReNet/ckpt_base.pth` (`worker`) |

---

## 6. Production HTTPS, Reverse Proxy & Security

- Terminate TLS at an external edge proxy (Nginx, Caddy, Traefik, or cloud load balancer) in front of `frontend:8080`.
- Only set `TRUSTED_PROXY_IPS` to the exact IP/CIDR of your TLS proxy so `X-Forwarded-Proto` is never spoofed by arbitrary clients (controlling conditional `Strict-Transport-Security`).
- `db` and `redis` communicate over the internal `bgremove_net` bridge network; in public production deployments, remove host port mappings (`5434:5432`, `6379:6379`, `8000:8000`) if only `frontend:8080` should be exposed.

---

## 7. Troubleshooting & Backup Considerations

- **PostgreSQL connection errors:** Check `docker compose ps db` and ensure `DB_PASSWORD` in `.env` matches the initialized `postgres_data` volume password.
- **Redis connection errors:** Run `docker compose exec redis redis-cli ping` and confirm `REDIS_PASSWORD` matches if Redis auth is enabled.
- **Worker memory usage:** BiRefNet requires ~4+ GB RAM; keep `--concurrency=1` on CPU nodes and avoid preloading multiple models simultaneously.
- **Backups:** Back up PostgreSQL regularly using `docker compose exec -T db pg_dump -U postgres bg_remover > backup.sql`, and back up `backend_storage` (or configure `STORAGE_BACKEND=s3` with bucket versioning).

---

## Split-VM Production Architecture (`TASK-OPS-05C-FIX`)

For two-Droplet DigitalOcean `blr1` production deployments (without modifying local single-host `docker-compose.yml` workflows):

- **API VM (`docker-compose.api.yml`):** Runs `frontend` (Nginx), `api` (FastAPI/Uvicorn), and `prometheus` (`remote_write` -> Grafana Cloud). Does **not** start `db`, `redis`, `worker`, or `beat`.
- **Worker VM (`docker-compose.worker.yml`):** Runs `worker` (`--pool=prefork --concurrency=1 -Q bg_removal`) and **exactly one** `beat` scheduler. Mounts `${MODEL_WEIGHTS_DIR:-/opt/bgremove/models}:/app/models:ro` and binds metrics strictly to `${WORKER_METRICS_BIND_IP:-127.0.0.1}:9100:9100` (set to `<WORKER_VPC_PRIVATE_IP>` in production).
- **External Managed Services:** Both VMs connect over DO VPC private networking + TLS to Managed PostgreSQL (`DB_SSL_MODE=require`, optional `DB_SSL_ROOT_CERT`), Managed Valkey (`REDIS_SSL=true`), and Cloudflare R2 (`STORAGE_BACKEND=s3`). Missing required env vars fail Compose interpolation immediately rather than falling back to `localhost`.

### PostgreSQL Connection Pool Budget (`22` Available Slots on 1 GiB Plan)

| Process | `DB_POOL_SIZE` | `DB_MAX_OVERFLOW` | Max Connections | Notes |
|---|---:|---:|---:|---|
| `api` (1 Uvicorn worker) | `3` | `4` | `7` | Override via env |
| `worker` (prefork child, `--concurrency=1`) | `1` | `1` | `2` | `worker_process_init` calls `engine.dispose()` |
| `beat` (scheduler) | `1` | `0` | `1` | Publishes to Valkey only (`0` runtime DB conns) |
| `alembic` / admin (`psql`) | Direct (`25060`) | N/A | `2` | Bypass PgBouncer for DDL/migrations |
| **Total Budget** | | | **`12`** | **`<= 14` target; `10` slots headroom under `22`** |

*Note: Scaling Uvicorn `--workers` or Celery `--concurrency` multiplies pool demand and requires recalculating the budget or routing app traffic through DigitalOcean Managed PgBouncer (`25061`, transaction mode; avoid session-level prepared statements).*

### Cloudflare Trusted Real Client IP & Firewall Requirements

1. **Cloudflare -> Nginx (`bg_remover_ui/nginx.conf`):** Uses `ngx_http_realip_module` (`set_real_ip_from` restricted to official Cloudflare IPv4/IPv6 CIDRs + loopback, `real_ip_header CF-Connecting-IP`, `real_ip_recursive on`) and only honours `X-Forwarded-Proto` from `$is_trusted_edge == 1`.
2. **Nginx -> FastAPI:** Nginx forwards `X-Real-IP $remote_addr`, `X-Forwarded-For $remote_addr`, and `X-Forwarded-Proto $effective_forwarded_proto`. FastAPI `TRUSTED_PROXY_IPS` must be set strictly to the Nginx Docker bridge CIDR/IP (never `*`).
3. **Firewall:** Restrict public TCP `80`/`443` on the API VM to Cloudflare IP ranges only; restrict SSH `22` to `<ADMIN_SSH_CIDR>`; restrict `:9100` on the Worker VM to `<API_VPC_PRIVATE_IP>` only.
4. **CIDR Maintenance:** Periodically compare `nginx.conf` against `https://www.cloudflare.com/ips-v4` and `https://www.cloudflare.com/ips-v6`, validate with `nginx -t`, and reload gracefully (`nginx -s reload`). Never use `0.0.0.0/0` or `::/0`.
