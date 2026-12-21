# Production Capacity, Cost Model & Operational Notes (FE-36)

## 1. Pre-Launch Cost Qualification

The pre-launch architecture (**Architecture A**: Neon Free + Backblaze B2 Free + local Docker via `docker-compose.cloud.yml`) incurs **\$0/month in additional cloud-compute subscriptions** *only while the FastAPI API, Celery worker, Celery Beat, and Redis run on the developer's own machine*. It is **not** continuous public production hosting.

---

## 2. Neon Free-Tier Compute & Hourly Outbox Audit Model

- **Current Neon Free Allowance:** `100 CU-hours/month`, `1 GB` PostgreSQL storage per project, `5 GB` public egress, and mandatory auto-suspend after `5 minutes` of inactivity.
- **Formula (Mathematical Upper-Bound Estimate, NOT Measured Usage):**

  $$\text{monthly CU-hours} = \text{audit wakeups} \times \frac{\text{active minutes per wakeup}}{60} \times \text{average CU size}$$

  - At `24 wakeups/day × 30 days = 720 wakeups/month`, `5 active minutes` per wakeup (until auto-suspend), and `0.25 CU`:
    `720 × (5 / 60) × 0.25 = 15.0 CU-hours/month` (illustrative upper bound).
  - At `1.0 CU`, the same upper bound is `60.0 CU-hours/month`.
- **Measured Usage:** Actual Neon CU-hours, compute size, and active duration must be observed directly in the Neon Console before changing `IDLE_OUTBOX_SAFETY_AUDIT_INTERVAL_SECONDS=3600`.

---

## 3. Backblaze B2 Storage Accounting

Distinguish the following when modeling B2 usage (`10 GB` always-free allowance, free egress up to `3×` average monthly stored volume):

1. **New objects written per month:** e.g., at `100 jobs/day` × `4 MB/job` (1.5 MB input + 2.5 MB output) = `~12 GB/month` written.
2. **Retained storage after 30-day expiration:** Steady-state retained volume under a 30-day retention policy is `~12 GB` (not unbounded `12 GB × N` growth), *provided* cleanup runs.
3. **Storage growth when cleanup fails:** Expired guest database rows do **not** physically delete B2 objects; if Beat/cleanup stops, B2 storage grows linearly with every uncleaned job.
4. **Object versioning:** If B2 Object Versioning is enabled for accidental-deletion recovery, deleted objects remain billed as non-current versions until lifecycle expiration purges them.

---

## 4. Production VPS Sizing Rationale (4 vCPU / 8 GB RAM Starting Point)

`4 vCPU / 8 GB RAM` is a **proposed starting point**, not a validated production guarantee:
- **Model & Inference Memory:** InSPyReNet (`367.5 MB` checkpoint) + PyTorch runtime (~1–2 GB RSS); BiRefNet peaks around `~4.25 GB` private memory during `1024×1024` CPU inference.
- **API, Redis & Beat Memory:** FastAPI + Uvicorn + Redis (AOF) + Celery Beat (~300–600 MB).
- **Worker Concurrency:** Keep `CELERY_WORKER_CONCURRENCY=1` so multiple model instances do not OOM the host.
- **OS & Container Headroom:** Leave ≥1.5–2 GB free for Linux page cache, Docker overhead, and inference spikes.

---

## 5. Password-Reset Email Delivery Reliability

- Current delivery (`app/api/routes/auth.py` → `deliver_password_reset_email`) uses FastAPI `BackgroundTasks` (in-memory). If the API process restarts mid-delivery, the reset email is lost (and SMTP failure invalidates the token).
- **Recommendation:** Keep `BackgroundTasks` for pre-launch only; before relying on password recovery in production, move `deliver_password_reset_email` onto the existing **Celery** worker queue (no new database table or schema change required).
