# BGRemove AI — GitHub Actions CI Pipeline (TASK-OPS-03)

The CI workflow is defined in [.github/workflows/ci.yml](../../.github/workflows/ci.yml). It performs **continuous integration and build validation only** — it never publishes container images, accesses production credentials, or deploys to any environment.

---

## 1. Triggers, Permissions & Concurrency

- **Triggers:** `push` to `main`, `pull_request` targeting `main`, and manual `workflow_dispatch`.
- **Permissions:** Least-privilege `contents: read`.
- **Concurrency:** Cancels superseded runs on the same branch/PR (`cancel-in-progress: true`).

---

## 2. CI Jobs & Blocking Behavior

| Job | Checks | Behavior |
|---|---|---|
| `backend` | Python 3.12, CPU PyTorch + `requirements.txt`, `pip check`, FastAPI/Celery imports, `pytest` (isolated SQLite/memory rate limiter, excluding real-weight inference tests) | **Blocking** |
| `frontend` | Node.js 22, `npm ci`, `npx tsc -b`, `npm run build` | **Blocking** |
| `frontend` (lint) | `npm run lint` | **Non-blocking** (`continue-on-error: true` for 9 pre-existing React Hooks baseline errors in `src/editor/EditImagePage.tsx` and `src/home/main_section.tsx`) |
| `docker-and-compose` | Build `bg_remover_backend/Dockerfile` (`push: false`), build `bg_remover_ui/Dockerfile` (`push: false`), `docker compose config --quiet` with dummy CI-only env vars | **Blocking** |
| `repo-hygiene` | `git diff --check`, verify no `.env` file is tracked in Git | **Blocking** |

> **Why real AI inference is excluded in CI:** `tests/test_birefnet_quality.py` and `tests/test_inspyrenet_integration.py` require multi-gigabyte local model checkpoints under `models/`, which are excluded from Git and Docker images.

---

## 3. Reproducing CI Checks Locally

### Backend (Windows PowerShell)
```powershell
Set-Location "D:\Common Files\bg_remover\bg_remover_backend"
& ".\.venv-ai\Scripts\python.exe" -m pip check
& ".\.venv-ai\Scripts\python.exe" -c "from app.main import app; from app.worker.celery_app import celery_app; print('Imports successful:', app.title, celery_app.main)"
& ".\.venv-ai\Scripts\pytest.exe" --ignore=tests/test_birefnet_quality.py --ignore=tests/test_inspyrenet_integration.py -v
```

### Frontend (Windows PowerShell)
```powershell
Set-Location "D:\Common Files\bg_remover\bg_remover_ui"
npm ci
npx tsc -b
npm run build
npm run lint
```

### Docker & Compose Validation (Windows PowerShell)
```powershell
Set-Location "D:\Common Files\bg_remover\bg_remover_backend"
docker build -t bgremove-backend:local .
docker compose config --quiet
Set-Location "D:\Common Files\bg_remover\bg_remover_ui"
docker build -t bgremove-frontend:local .
```
