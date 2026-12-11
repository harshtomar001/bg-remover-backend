# BGRemove AI — Object Storage Architecture

BGRemove AI uses a provider-agnostic `StorageInterface` (`app/services/storage_interface.py`) with two implementations:

- `LocalFilesystemStorage` (`app/services/local_storage.py`) — default local development backend.
- `S3ObjectStorage` (`app/services/s3_storage.py`) — `boto3`-based adapter supporting **AWS S3**, **Cloudflare R2**, and **MinIO**.

Both FastAPI and Celery workers resolve the active backend through `app/services/image_storage_service.py` (`get_storage()`), ensuring identical logical storage-key resolution across API and worker processes.

---

## 1. Logical Storage-Key Structure

Database tables (`images`, `processing_jobs`) store logical POSIX keys rather than machine-specific filesystem paths or bucket names:

- Authenticated staged job inputs: `jobs/{user_id}/{job_id}/original{ext}` (deleted after worker completion)
- Authenticated permanent originals: `users/{user_id}/originals/{image_id}{ext}`
- Authenticated permanent processed PNGs: `users/{user_id}/processed/{image_id}.png`
- Guest staged inputs: `guests/{job_id}/original{ext}`
- Guest processed PNGs: `guests/{job_id}/processed.png`

Keys are validated by `validate_storage_key()` to reject empty strings, null bytes, backslashes, leading slashes, absolute paths, and `..` traversal segments. When `S3_PREFIX` is set, all S3 keys are scoped under `{S3_PREFIX}/{logical_key}`.

---

## 2. Environment Variables

| Variable | Default | Description |
|---|---|---|
| `STORAGE_BACKEND` | `local` | `"local"` or `"s3"` |
| `STORAGE_ROOT` | `./storage` | Base directory for local filesystem storage |
| `S3_BUCKET` | `None` | Target bucket name (required when `STORAGE_BACKEND=s3`) |
| `S3_REGION` | `us-east-1` | AWS region (`auto` for Cloudflare R2) |
| `S3_ENDPOINT_URL` | `None` | Custom S3-compatible endpoint URL (R2 or MinIO) |
| `S3_ACCESS_KEY_ID` | `None` | Static access key (omit on AWS when using IAM roles) |
| `S3_SECRET_ACCESS_KEY` | `None` | Static secret key (omit on AWS when using IAM roles) |
| `S3_SESSION_TOKEN` | `None` | Optional temporary STS session token |
| `S3_PREFIX` | `""` | Optional key prefix inside the bucket (e.g. `prod` or `staging`) |
| `S3_ADDRESSING_STYLE` | `auto` | `"auto"`, `"path"`, or `"virtual"` |
| `S3_CONNECT_TIMEOUT_SECONDS` | `5.0` | Botocore socket connect timeout |
| `S3_READ_TIMEOUT_SECONDS` | `30.0` | Botocore socket read timeout |
| `S3_MAX_ATTEMPTS` | `3` | Botocore standard retry attempts |

---

## 3. Provider Configurations

### Local Development (Default)

```env
STORAGE_BACKEND=local
STORAGE_ROOT=D:\Common Files\bg_remover\bg_remover_backend\storage
```

### AWS S3 (IAM Role / Instance Profile Recommended)

```env
STORAGE_BACKEND=s3
STORAGE_BUCKET_NAME_NOT_USED=ignore
S3_BUCKET=bgremove-prod-assets
S3_REGION=us-east-1
S3_PREFIX=prod
S3_ADDRESSING_STYLE=auto
# Omit S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY to use IAM roles / ECS task roles
```

### Cloudflare R2

```env
STORAGE_BACKEND=s3
S3_BUCKET=bgremove-prod-assets
S3_REGION=auto
S3_ENDPOINT_URL=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
S3_ACCESS_KEY_ID=<R2_ACCESS_KEY_ID>
S3_SECRET_ACCESS_KEY=<R2_SECRET_ACCESS_KEY>
S3_PREFIX=prod
S3_ADDRESSING_STYLE=path
```

### MinIO (Local / Self-Hosted S3-Compatible)

```env
STORAGE_BACKEND=s3
S3_BUCKET=bgremove-dev
S3_REGION=us-east-1
S3_ENDPOINT_URL=http://localhost:9000
S3_ACCESS_KEY_ID=<MINIO_ROOT_USER>
S3_SECRET_ACCESS_KEY=<MINIO_ROOT_PASSWORD>
S3_ADDRESSING_STYLE=path
```

---

## 4. Bucket Permissions & Security

- Keep buckets **private** (block all public access). Images are served exclusively through authenticated FastAPI endpoints (`/images/{id}/original`, `/images/{id}/processed`) or capability-protected `/api/v1/jobs/{job_id}/result`.
- Minimum IAM / R2 token permissions required for API & Worker roles:
  - `s3:PutObject`
  - `s3:GetObject`
  - `s3:DeleteObject`
  - `s3:ListBucket` (for `delete_prefix` / batch cleanup)
- HTTP response caching:
  - Authenticated user images emit `Cache-Control: private, max-age=31536000, immutable`.
  - Expiring guest job results emit `Cache-Control: private, no-store`.

---

## 5. Streaming, Failures, and Deletion Semantics

- FastAPI image retrieval routes (`images.py`, `jobs.py`) stream responses using `StreamingResponse` and offload blocking storage calls via `run_in_threadpool`, closing underlying file handles and S3 `StreamingBody` streams via `BackgroundTask(stream.close)`.
- PostgreSQL and S3 are not a single atomic transaction:
  - On upload/job staging failure, compensating `delete_image` cleanup removes staged objects.
  - On user image deletion (`delete_user_image`), storage objects are deleted **before** committing database deletion so DB records are not removed if object storage fails.
  - On expired guest cleanup (`cleanup_expired_guest_jobs`), job records are retained if storage deletion fails so the next Celery Beat run can retry.

---

## 6. Migration & Backup Considerations

- **Migrating existing local files to S3/R2**: Sync the contents of `STORAGE_ROOT` (`users/`, `guests/`) to `s3://<S3_BUCKET>/<S3_PREFIX>/` while preserving the exact relative key structure before switching `STORAGE_BACKEND=s3` on API and Celery worker processes.
- **Backup & Recovery**: Enable bucket versioning and lifecycle expiration rules (e.g., expiring `guests/` objects as a defense-in-depth safeguard alongside Celery Beat `cleanup_expired_guest_jobs`). Back up PostgreSQL separately so `images` and `processing_jobs` metadata remains consistent with object versions.
