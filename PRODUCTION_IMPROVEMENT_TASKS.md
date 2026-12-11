# BGRemove AI — Production Improvement Tasks

This document serves as the implementation tracking checklist for transitioning BGRemove AI from its current MVP state to a secure, reliable, scalable, production-grade application.

---

## 1. Backend

### TASK-BE-01: Freeze Missing Production Dependencies
- **Priority:** P0 — Critical
- **Description:** Update `requirements.txt` to include all production dependencies currently installed in `.venv-ai` but absent from the file (`SQLAlchemy`, `psycopg`, `psycopg-binary`, `alembic`, `pydantic-settings`, `PyJWT`, `argon2-cffi`, `pwdlib`, `transparent-background`, etc.).
- **Relevant Files:** `bg_remover_backend/requirements.txt`
- **Dependencies:** None.
- **Acceptance Criteria:** A clean Python virtual environment can install `requirements.txt` and successfully import `app.main:app` and run `alembic upgrade head` without missing module errors.
- **Status:** Not Started

### TASK-BE-02: Fix Relative `.env` Path Resolution
- **Priority:** P0 — Critical
- **Description:** Update `Settings` in `app/core/config.py` to configure `env_file = BASE_DIR / ".env"` instead of the relative `env_file = ".env"`. Also remove duplicate `STORAGE_ROOT` definition on line 31.
- **Relevant Files:** `bg_remover_backend/app/core/config.py`
- **Dependencies:** None.
- **Acceptance Criteria:** Starting the application or running tests from any working directory (e.g., repository root) successfully locates `.env` and initializes `Settings` without validation errors.
- **Status:** Not Started

### TASK-BE-03: Unify API Versioning Under `/api/v1`
- **Priority:** P2 — Medium
- **Description:** Mount all router groups (`auth`, `users`, `images`, `remove_background`) consistently under the `/api/v1` prefix. Update cookie paths and frontend API paths accordingly.
- **Relevant Files:** `bg_remover_backend/app/main.py`, `bg_remover_backend/app/core/config.py`, `bg_remover_ui/src/api/*.ts`
- **Dependencies:** None.
- **Acceptance Criteria:** All REST endpoints begin with `/api/v1/` (`/api/v1/auth/*`, `/api/v1/users/*`, `/api/v1/images/*`, `/api/v1/remove-background`), with backward compatibility or frontend alignment.
- **Status:** Not Started

### TASK-BE-04: Implement Global Exception Handler & Standardized JSON Errors
- **Priority:** P2 — Medium
- **Description:** Add global exception handlers in FastAPI for unhandled exceptions (`Exception`, `RequestValidationError`, `SQLAlchemyError`) returning standard RFC 7807 problem details or `{ "detail": "...", "code": "..." }`.
- **Relevant Files:** `bg_remover_backend/app/main.py`
- **Dependencies:** None.
- **Acceptance Criteria:** Uncaught server errors return a clean HTTP 500 JSON payload without leaking internal stack traces or database driver specifics to the client.
- **Status:** Not Started

---

## 2. Frontend

### TASK-FE-01: Fix ESLint React Hook Errors and Mutable Ref Access During Render
- **Priority:** P0 — Critical
- **Description:** Fix all 9 ESLint React hook errors reported by `npm run lint`. Specifically, resolve reading `undoStack.current` and `redoStack.current` during render in `EditImagePage.tsx`, and remove synchronous `setState` calls inside `useEffect` in `EditImagePage.tsx` and `main_section.tsx`.
- **Relevant Files:** `bg_remover_ui/src/editor/EditImagePage.tsx`, `bg_remover_ui/src/home/main_section.tsx`
- **Dependencies:** None.
- **Acceptance Criteria:** `npm run lint` completes with 0 errors and 0 warnings. Undo/redo buttons correctly re-render when history states change.
- **Status:** Not Started

### TASK-FE-02: Fix State Loss on Page Refresh in `ResultPage`
- **Priority:** P1 — High
- **Description:** Prevent `ResultPage.tsx` from redirecting to `/` on page refresh. If `selectedImage` or `processedImage` are missing from `SelectedImageContext`, attempt recovery using `loadEditorImages()` from IndexedDB or fetch the image from backend if `processedImageId` exists.
- **Relevant Files:** `bg_remover_ui/src/result/ResultPage.tsx`, `bg_remover_ui/src/utils/editorImageStorage.ts`
- **Dependencies:** None.
- **Acceptance Criteria:** Refreshing the browser on `/result/:imageName` restores the preview and comparison slider without losing the processed result.
- **Status:** Not Started

### TASK-FE-03: Route Code Splitting with `React.lazy`
- **Priority:** P2 — Medium
- **Description:** Implement dynamic imports (`React.lazy` + `<Suspense>`) for route-level components (`EditImagePage`, `DashboardPage`, `ResultPage`, `PreviewPage`, `InfoPage`).
- **Relevant Files:** `bg_remover_ui/src/App.tsx`
- **Dependencies:** None.
- **Acceptance Criteria:** Initial landing page bundle size is reduced; editor and dashboard chunks load only when navigating to those respective routes.
- **Status:** Not Started

### TASK-FE-04: Theme Management Refactoring via `ThemeContext`
- **Priority:** P3 — Low
- **Description:** Eliminate prop drilling of `dark` and `onToggleTheme` across all pages and toolbars by introducing a centralized `ThemeContext` and `useTheme` hook.
- **Relevant Files:** `bg_remover_ui/src/App.tsx`, `bg_remover_ui/src/context/ThemeContext.tsx`, `bg_remover_ui/src/home/toolbar.tsx`, `bg_remover_ui/src/home/Home.tsx`, `bg_remover_ui/src/dashboard/DashboardPage.tsx`
- **Dependencies:** None.
- **Acceptance Criteria:** All components access and toggle theme via `useTheme()`; no component passes theme props down manually.
- **Status:** Not Started

### TASK-FE-05: Remove or Complete "Continue with Facebook" Button
- **Priority:** P2 — Medium
- **Description:** Either implement Facebook OAuth in backend and frontend, or remove the non-functional "Continue with Facebook" button from the login screen.
- **Relevant Files:** `bg_remover_ui/src/auth/authentication.tsx`
- **Dependencies:** None.
- **Acceptance Criteria:** No non-functional buttons are visible on the authentication screen.
- **Status:** Not Started

---

## 3. Authentication

### TASK-AUTH-01: Implement Backend Password Reset (OTP Flow)
- **Priority:** P1 — High
- **Description:** Implement `POST /auth/forgot-password` (generate 6-digit OTP, store with 10-minute expiry, dispatch email) and `POST /auth/reset-password` (verify OTP, update Argon2 hash, revoke active sessions) matching the frontend `forgotpassword.tsx` contract.
- **Relevant Files:** `bg_remover_backend/app/api/routes/auth.py`, `bg_remover_backend/app/services/auth_service.py`, `bg_remover_backend/app/models/user.py`
- **Dependencies:** Email service (SMTP, SES, or Resend).
- **Acceptance Criteria:** User can submit their email, receive an OTP, submit new password with OTP, and successfully log in with the new password.
- **Status:** Not Started

### TASK-AUTH-02: User Profile Update and Account Deletion UI Integration
- **Priority:** P2 — Medium
- **Description:** Wire the existing backend endpoints `PATCH /users/me` and `DELETE /users/me` into interactive forms on the Dashboard Profile tab (`DashboardPage.tsx`).
- **Relevant Files:** `bg_remover_ui/src/dashboard/DashboardPage.tsx`, `bg_remover_ui/src/api/auth.ts`
- **Dependencies:** None.
- **Acceptance Criteria:** Authenticated user can change their display name from the dashboard and trigger account deletion with confirmation.
- **Status:** Not Started

### TASK-AUTH-03: Periodic Revocation & Expired Session Pruning
- **Priority:** P2 — Medium
- **Description:** Add a scheduled task or cron job to prune revoked and expired rows from the `refresh_sessions` table to prevent table bloat over time.
- **Relevant Files:** `bg_remover_backend/app/services/refresh_session_service.py`
- **Dependencies:** None.
- **Acceptance Criteria:** Expired sessions older than 30 days are automatically deleted on a recurring schedule.
- **Status:** Not Started

---

## 4. Security

### TASK-SEC-01: Rate Limiting on Auth and Processing Endpoints
- **Priority:** P0 — Critical
- **Description:** Add rate limiting via `slowapi` (backed by Redis or in-memory) to `/auth/login` (5/min per IP), `/auth/register` (3/min per IP), `/auth/google` (10/min per IP), and `/api/v1/remove-background` (10/min per IP for guests, 30/min for authenticated users).
- **Relevant Files:** `bg_remover_backend/app/main.py`, `bg_remover_backend/app/api/routes/auth.py`, `bg_remover_backend/app/api/routes/remove_background.py`
- **Dependencies:** None (or Redis if multi-pod).
- **Acceptance Criteria:** Exceeding threshold returns HTTP 429 Too Many Requests with standard `Retry-After` header.
- **Status:** Not Started

### TASK-SEC-02: Decompression Bomb & Image Dimension Restrictions
- **Priority:** P1 — High
- **Description:** Add explicit pixel dimension limits in image validation. Reject any uploaded image whose width or height exceeds 4096 pixels with HTTP 400.
- **Relevant Files:** `bg_remover_backend/app/api/routes/remove_background.py`
- **Dependencies:** None.
- **Acceptance Criteria:** Uploading an image larger than 4096×4096 pixels immediately returns HTTP 400 ("Image dimensions must not exceed 4096×4096 pixels") without attempting model inference.
- **Status:** Not Started

### TASK-SEC-03: Production Security Headers Middleware
- **Priority:** P2 — Medium
- **Description:** Add security response headers middleware (`HSTS`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`).
- **Relevant Files:** `bg_remover_backend/app/main.py`
- **Dependencies:** None.
- **Acceptance Criteria:** Security scanner / curl verification confirms presence of security headers on all API responses.
- **Status:** Not Started

---

## 5. Database

### TASK-DB-01: Add Composite Index for User Image History
- **Priority:** P2 — Medium
- **Description:** Create an Alembic migration adding a composite index on `images (user_id, created_at DESC, id DESC)`.
- **Relevant Files:** `bg_remover_backend/alembic/versions/*`, `bg_remover_backend/app/models/image.py`
- **Dependencies:** None.
- **Acceptance Criteria:** `EXPLAIN ANALYZE` on `get_user_image_history` query demonstrates an index scan using the composite index without filesort.
- **Status:** Not Started

### TASK-DB-02: Database Connection Pool Tuning
- **Priority:** P2 — Medium
- **Description:** Make database pool parameters configurable via environment variables (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT`).
- **Relevant Files:** `bg_remover_backend/app/core/config.py`, `bg_remover_backend/app/db/database.py`
- **Dependencies:** None.
- **Acceptance Criteria:** Pool sizes can be adjusted for containerized workloads without code modifications.
- **Status:** Not Started

---

## 6. AI Inference

### TASK-AI-01: Asynchronous Task Queue for Inference (Redis + Celery / ARQ)
- **Priority:** P0 — Critical
- **Description:** Decouple inference from HTTP handlers.
  1. `POST /api/v1/remove-background` writes input to temporary storage, creates an `Image` record with status `pending`, pushes a job to Redis, and returns HTTP 202 with `{ "job_id": "...", "status": "pending" }`.
  2. Background worker consumes jobs, runs model inference, saves output PNG, updates record to `completed`, and updates Redis status.
  3. Client polls `GET /api/v1/jobs/{job_id}` or listens via WebSocket/SSE.
- **Relevant Files:** `bg_remover_backend/app/services/worker.py`, `bg_remover_backend/app/api/routes/remove_background.py`, `bg_remover_ui/src/api/backgroundRemoval.ts`, `bg_remover_ui/src/preview/ImagePreview.tsx`
- **Dependencies:** Redis instance.
- **Acceptance Criteria:** API handler responds in <150ms. Web workers never block during AI inference. Multiple jobs queue cleanly without dropping connections.
- **Status:** Not Started

### TASK-AI-02: Switch Default Model to InSPyReNet & Enable GPU Execution
- **Priority:** P1 — High
- **Description:**
  1. Configure `device = torch.device("cuda" if torch.cuda.is_available() else "cpu")` across all model services.
  2. Set default production model to `inspyrenet` for superior Dice benchmark accuracy and 3–4× faster inference latency.
  3. Allow optional query parameter `?model=inspyrenet|birefnet|birefnet_hr` on removal endpoint.
- **Relevant Files:** `bg_remover_backend/app/services/inspyrenet_service.py`, `bg_remover_backend/app/services/birefnet_service.py`, `bg_remover_backend/app/services/birefnet_hr_service.py`, `bg_remover_backend/app/api/routes/remove_background.py`
- **Dependencies:** NVIDIA CUDA drivers / PyTorch GPU wheel on production worker instances.
- **Acceptance Criteria:** On CUDA-enabled hosts, model loads into VRAM and processes a 1024×1024 image in <2 seconds.
- **Status:** Not Started

---

## 7. Storage

### TASK-ST-01: Object Storage Adapter (S3 / Cloudflare R2)
- **Priority:** P1 — High
- **Description:** Abstract `ImageStorageService` to support cloud object storage (S3 / Cloudflare R2 / MinIO) alongside local filesystem storage via `boto3`. Make storage provider configurable via `STORAGE_BACKEND=local|s3`.
- **Relevant Files:** `bg_remover_backend/app/services/image_storage_service.py`, `bg_remover_backend/app/core/config.py`
- **Dependencies:** AWS S3 or Cloudflare R2 bucket credentials.
- **Acceptance Criteria:** Uploads and downloads transparently read and write from the configured S3/R2 bucket using presigned URLs or direct byte streaming.
- **Status:** Not Started

### TASK-ST-02: Cache Headers on Processed Image Assets
- **Priority:** P2 — Medium
- **Description:** Add HTTP caching headers (`Cache-Control: private, max-age=31536000, immutable`) to `GET /images/{id}/original` and `GET /images/{id}/processed`.
- **Relevant Files:** `bg_remover_backend/app/api/routes/images.py`
- **Dependencies:** None.
- **Acceptance Criteria:** Browsers cache history thumbnails and assets, eliminating redundant network downloads when revisiting the dashboard.
- **Status:** Not Started

---

## 8. Testing

### TASK-TEST-01: Frontend Vitest and Component Test Suite
- **Priority:** P1 — High
- **Description:** Install Vitest, `@testing-library/react`, and `jsdom`. Write automated tests for:
  1. `AuthContext` (initialization, login, renewal, logout).
  2. `apiRequest` (bearer header injection, 401 refresh interceptor).
  3. `ImagePreview` (file validation, upload trigger, error handling).
  4. `ResultPage` (comparison slider rendering, background selection, download handler).
- **Relevant Files:** `bg_remover_ui/package.json`, `bg_remover_ui/vite.config.ts`, `bg_remover_ui/src/**/*.test.tsx`
- **Dependencies:** None.
- **Acceptance Criteria:** `npm test` runs in CI and passes with >75% coverage across core auth and workflow components.
- **Status:** Not Started

### TASK-TEST-02: End-to-End Test Suite (Playwright)
- **Priority:** P2 — Medium
- **Description:** Set up Playwright for automated E2E tests verifying complete user flows: user registration, login, image upload, background removal, result download, and history verification.
- **Relevant Files:** `e2e/*`, `package.json`
- **Dependencies:** Test runner environment.
- **Acceptance Criteria:** Headless browser test suite executes in under 2 minutes in CI against a test database.
- **Status:** Not Started

---

## 9. DevOps & Deployment

### TASK-OPS-01: Production Dockerfiles
- **Priority:** P0 — Critical
- **Description:**
  1. Create `bg_remover_backend/Dockerfile` with non-root user, Python 3.12, Uvicorn, and model cache mounting.
  2. Create `bg_remover_ui/Dockerfile` multi-stage build (Node 22 builder + Nginx Alpine runner with SPA routing config).
- **Relevant Files:** `bg_remover_backend/Dockerfile`, `bg_remover_ui/Dockerfile`, `bg_remover_ui/nginx.conf`
- **Dependencies:** Fixed `requirements.txt`.
- **Acceptance Criteria:** Both containers build cleanly and can be orchestrated together.
- **Status:** Not Started

### TASK-OPS-02: Complete `docker-compose.yml` Orchestration
- **Priority:** P1 — High
- **Description:** Update `docker-compose.yml` (or create `docker-compose.prod.yml`) to orchestrate:
  - `frontend` (Nginx serving built React app).
  - `backend` (FastAPI API server).
  - `worker` (Celery/ARQ inference worker).
  - `redis` (Job queue and cache).
  - `db` (PostgreSQL 16).
- **Relevant Files:** `docker-compose.yml`, `docker-compose.prod.yml`
- **Dependencies:** Dockerfiles from TASK-OPS-01.
- **Acceptance Criteria:** `docker compose up -d` launches the entire application stack in a working state.
- **Status:** Not Started

### TASK-OPS-03: CI/CD Pipeline (GitHub Actions)
- **Priority:** P1 — High
- **Description:** Create `.github/workflows/ci.yml` to run:
  - Backend: Ruff linting, alembic check, pytest suite.
  - Frontend: `npm run lint`, `npm run build`, Vitest suite.
  - Docker: Build validation.
- **Relevant Files:** `.github/workflows/ci.yml`
- **Dependencies:** None.
- **Acceptance Criteria:** Pull requests and pushes to `main` trigger automated validation and fail on lint/test errors.
- **Status:** Not Started

---

## 10. Monitoring & Observability

### TASK-MON-01: Structured JSON Logging & Request Correlation
- **Priority:** P1 — High
- **Description:** Replace all `print()` statements with standard `logging`. Implement middleware to attach a unique `X-Request-ID` to every request and log in structured JSON (timestamp, request_id, user_id, method, path, status, latency_ms).
- **Relevant Files:** `bg_remover_backend/app/main.py`, `bg_remover_backend/app/core/logging.py`
- **Dependencies:** None.
- **Acceptance Criteria:** All logs emit structured JSON suitable for Datadog, CloudWatch, or Grafana Loki.
- **Status:** Not Started

### TASK-MON-02: Sentry Integration for Exception Tracking
- **Priority:** P1 — High
- **Description:** Add `sentry-sdk[fastapi]` to backend and `@sentry/react` to frontend, configured via `SENTRY_DSN` environment variable.
- **Relevant Files:** `bg_remover_backend/app/main.py`, `bg_remover_ui/src/main.tsx`
- **Dependencies:** Sentry project DSN.
- **Acceptance Criteria:** Unhandled exceptions in backend or frontend capture stack traces, breadcrumbs, and user context in Sentry dashboard.
- **Status:** Not Started

### TASK-MON-03: Deep Health Check Endpoint
- **Priority:** P2 — Medium
- **Description:** Update `/health` endpoint to perform active dependency probes (PostgreSQL ping `SELECT 1`, Redis ping, Model readiness check) returning HTTP 200 when ready or HTTP 503 if any core dependency is down.
- **Relevant Files:** `bg_remover_backend/app/main.py`
- **Dependencies:** None.
- **Acceptance Criteria:** Orchestrator (Docker/K8s/AWS ALB) can rely on `/health` for zero-downtime rolling deployments.
- **Status:** Not Started
