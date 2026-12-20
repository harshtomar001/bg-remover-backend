import asyncio
import io
import json
import logging
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image as PILImage
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.logging import (
    JsonLogFormatter,
    clear_context,
    get_request_id,
    redact_sensitive_text,
    set_job_context,
    set_request_id,
)
from app.core.metrics import METRICS_REGISTRY, collect_runtime_metrics
from app.core.observability import resolve_request_id
from app.db.database import Base, get_db
from app.main import app
from app.models.processing_job import ProcessingJob
from app.worker import tasks


# ---------------------------------------------------------------------------
# Logging & Sensitive-Data Redaction Tests
# ---------------------------------------------------------------------------


def test_json_formatter_includes_schema_correlation_and_exception():
    formatter = JsonLogFormatter(service_name="bgremove-test")
    clear_context()
    set_job_context(request_id="req-123", job_id="job-456", task_id="task-789")
    try:
        try:
            raise ValueError("bad value for token=supersecret123")
        except ValueError:
            import sys

            record = logging.LogRecord(
                name="app.test",
                level=logging.ERROR,
                pathname=__file__,
                lineno=1,
                msg="Operation failed for user@example.com",
                args=(),
                exc_info=sys.exc_info(),
            )
            record.event = "test_failure"
            record.access_token = "raw-guest-capability-token"
            rendered = formatter.format(record)
    finally:
        clear_context()

    data = json.loads(rendered)
    assert data["severity"] == "ERROR"
    assert data["logger"] == "app.test"
    assert data["service"] == "bgremove-test"
    assert data["request_id"] == "req-123"
    assert data["job_id"] == "job-456"
    assert data["task_id"] == "task-789"
    assert data["event"] == "test_failure"
    assert data["exception_type"] == "ValueError"
    assert data["access_token"] == "[REDACTED]"
    assert "raw-guest-capability-token" not in rendered
    assert "supersecret123" not in rendered
    assert "user@example.com" not in rendered


def test_sensitive_text_redaction_covers_headers_cookies_signed_urls_and_base64():
    raw = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secret.sig "
        "Cookie: bgremove_refresh=super-refresh-cookie "
        "X-Job-Token: guest-cap-999 "
        "password=my-db-pass "
        "https://r2.example.com/obj.png?X-Amz-Signature=deadbeef&token=abc123 "
        "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="
    )
    redacted = redact_sensitive_text(raw)
    for secret in [
        "eyJhbGciOiJIUzI1NiJ9.secret.sig",
        "super-refresh-cookie",
        "guest-cap-999",
        "my-db-pass",
        "deadbeef",
        "abc123",
        "iVBORw0KGgoAAAANSUhEUg==",
    ]:
        assert secret not in redacted


# ---------------------------------------------------------------------------
# Request Correlation Tests
# ---------------------------------------------------------------------------


def test_request_id_validation_and_generation():
    assert resolve_request_id("req-abc_123.xyz") == "req-abc_123.xyz"

    # Oversized, whitespace/newline, or unsafe characters are replaced
    for bad in ["", "a" * 65, "bad\nheader", "bad value", "<script>"]:
        generated = resolve_request_id(bad)
        assert generated != bad
        assert len(generated) == 36


def test_http_request_id_echoed_generated_and_isolated():
    with TestClient(app) as client:
        r1 = client.get("/health", headers={"X-Request-ID": "valid-req-id-1"})
        assert r1.status_code == 200
        assert r1.headers["X-Request-ID"] == "valid-req-id-1"

        r2 = client.get("/health", headers={"X-Request-ID": "invalid\nvalue"})
        assert r2.status_code == 200
        assert r2.headers["X-Request-ID"] != "invalid\nvalue"
        assert len(r2.headers["X-Request-ID"]) == 36

        r3 = client.get("/health")
        assert r3.status_code == 200
        assert r3.headers["X-Request-ID"] != r2.headers["X-Request-ID"]

    assert get_request_id() is None


def test_concurrent_async_requests_do_not_leak_request_context():
    async def _run():
        set_request_id("outer")

        async def worker_coro(cid: str):
            set_request_id(cid)
            await asyncio.sleep(0.01)
            assert get_request_id() == cid
            clear_context()

        await asyncio.gather(worker_coro("cid-a"), worker_coro("cid-b"))
        assert get_request_id() == "outer"
        clear_context()

    asyncio.run(_run())


def test_api_to_worker_correlation_propagation(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    from app.services import image_storage_service

    storage_root = tmp_path / "storage"
    storage_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(image_storage_service, "STORAGE_ROOT", storage_root)
    monkeypatch.setattr(tasks, "SessionLocal", SessionFactory)

    captured_headers = {}

    def fake_apply_async(*, args, task_id, headers=None, **_kwargs):
        captured_headers["args"] = args
        captured_headers["task_id"] = task_id
        captured_headers["headers"] = headers
        return MagicMock(id=task_id)

    monkeypatch.setattr(
        "app.api.routes.remove_background.process_background_removal.apply_async",
        fake_apply_async,
    )

    class _FakeModel:
        def remove_background(self, img):
            # Inside worker execution, request_id context must match propagated header
            assert get_request_id() == "trace-corr-42"
            return PILImage.new("RGBA", img.size, (1, 2, 3, 255))

    monkeypatch.setattr(tasks, "get_or_load_model", lambda _name: _FakeModel())

    def override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        buf = io.BytesIO()
        PILImage.new("RGBA", (8, 8), (10, 20, 30, 255)).save(buf, format="PNG")

        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/remove-background",
                headers={"X-Request-ID": "trace-corr-42"},
                files={"file": ("test.png", buf.getvalue(), "image/png")},
            )
            assert resp.status_code == 202
            assert resp.headers["X-Request-ID"] == "trace-corr-42"
            job_id = resp.json()["job_id"]

        assert captured_headers["headers"] == {"request_id": "trace-corr-42"}

        # Simulate Celery worker receiving propagated request_id header
        tasks.process_background_removal.push_request(
            id=job_id,
            headers={"request_id": "trace-corr-42"},
        )
        try:
            result = tasks.process_background_removal.run(job_id)
            assert result["status"] == "completed"
        finally:
            tasks.process_background_removal.pop_request()
            assert get_request_id() is None
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


# ---------------------------------------------------------------------------
# Metrics & Health / Readiness Tests
# ---------------------------------------------------------------------------


def test_metrics_endpoint_uses_route_templates_and_degrades_safely_without_redis(
    monkeypatch,
    isolated_sqlite_db,
):
    def fake_redis_fail(*_args, **_kwargs):
        raise ConnectionError("redis unreachable: redis://:super-secret@redis:6379/0")

    monkeypatch.setattr("app.core.metrics.redis.Redis.from_url", fake_redis_fail)
    monkeypatch.setattr(settings, "METRICS_AUTH_TOKEN", None)

    with TestClient(app) as client:
        # Hit an endpoint with a UUID path param to confirm route template is used, not raw UUID
        fake_id = str(uuid.uuid4())
        job_response = client.get(f"/api/v1/jobs/{fake_id}")
        assert job_response.status_code == 404

        resp = client.get("/metrics")
        assert resp.status_code == 200
        body = resp.text

        assert "bgremove_http_requests_total" in body
        assert 'route="/jobs/{job_id}"' in body
        assert fake_id not in body
        assert "bgremove_redis_up 0.0" in body
        assert "super-secret" not in body
        assert settings.JWT_SECRET_KEY not in body


def test_metrics_endpoint_enforces_optional_bearer_token(monkeypatch):
    monkeypatch.setattr(settings, "METRICS_AUTH_TOKEN", "metrics-secret-token")
    monkeypatch.setattr("app.core.metrics.redis.Redis.from_url", MagicMock())
    collect_runtime_metrics()

    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 401
        assert (
            client.get("/metrics", headers={"Authorization": "Bearer metrics-secret-token"}).status_code
            == 200
        )


def test_liveness_succeeds_and_readiness_reports_dependency_failures_safely(monkeypatch):
    def failing_db():
        raise RuntimeError("postgresql://postgres:real-db-secret@db:5432/bg_remover")

    def failing_redis(*_args, **_kwargs):
        raise RuntimeError("redis://:real-redis-secret@redis:6379/0")

    monkeypatch.setattr("app.main.SessionLocal", failing_db)
    monkeypatch.setattr("app.main.redis.Redis.from_url", failing_redis)

    with TestClient(app) as client:
        # Liveness remains 200 even when DB and Redis are down
        live = client.get("/health")
        assert live.status_code == 200
        assert live.json() == {"status": "healthy"}

        # Readiness returns 503 with safe status names and zero leaked connection strings
        ready = client.get("/ready")
        assert ready.status_code == 503
        payload = ready.json()
        assert payload["status"] == "not_ready"
        assert payload["checks"]["database"] == "unavailable"
        assert payload["checks"]["redis"] == "unavailable"
        assert "real-db-secret" not in ready.text
        assert "real-redis-secret" not in ready.text


# ---------------------------------------------------------------------------
# TASK-MON-01-C1 Corrective Tests
# ---------------------------------------------------------------------------


def test_metrics_authentication_hardening(monkeypatch):
    from app.core.config import Settings

    # Explicit empty or whitespace token is rejected at config validation
    for bad_token in ["", "   "]:
        with pytest.raises(ValueError, match="METRICS_AUTH_TOKEN"):
            Settings(
                DB_PASSWORD="pw",
                JWT_SECRET_KEY="secret",
                METRICS_AUTH_TOKEN=bad_token,
            )

    # Disabled metrics returns 404
    monkeypatch.setattr(settings, "METRICS_ENABLED", False)
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 404

    # Empty/whitespace runtime token fails closed (503) without leaking token
    monkeypatch.setattr(settings, "METRICS_ENABLED", True)
    for bad_token in ["", "   "]:
        monkeypatch.setattr(settings, "METRICS_AUTH_TOKEN", bad_token)
        with TestClient(app) as client:
            resp = client.get("/metrics")
            assert resp.status_code == 503

    # Valid non-empty token enforces Bearer match
    monkeypatch.setattr(settings, "METRICS_AUTH_TOKEN", "prod-metrics-tok")
    monkeypatch.setattr("app.core.metrics.redis.Redis.from_url", MagicMock())
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert (
            client.get("/metrics", headers={"Authorization": "Bearer prod-metrics-tok"}).status_code
            == 200
        )


def test_worker_metrics_registry_and_http_endpoint(monkeypatch):
    import urllib.request
    from app.core import metrics as metrics_mod

    monkeypatch.setattr(metrics_mod, "_worker_metrics_server_started", False)
    monkeypatch.setattr(settings, "WORKER_METRICS_ENABLED", True)

    # Bind to ephemeral port 0? start_http_server takes an explicit port, so pick a free port first
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]

    started = metrics_mod.start_worker_metrics_server(host="127.0.0.1", port=free_port)
    assert started is True

    metrics_mod.JOBS_COMPLETED_TOTAL.labels(model_name="inspyrenet", outcome="completed").inc()
    metrics_mod.JOBS_RETRIED_TOTAL.labels(model_name="inspyrenet").inc()

    with urllib.request.urlopen(f"http://127.0.0.1:{free_port}/metrics", timeout=2) as resp:
        assert resp.status == 200
        worker_body = resp.read().decode("utf-8")

    assert "bgremove_worker_up 1.0" in worker_body
    assert 'bgremove_jobs_completed_total{model_name="inspyrenet",outcome="completed"}' in worker_body
    assert 'bgremove_jobs_retried_total{model_name="inspyrenet"}' in worker_body
    # Worker endpoint must not emit API HTTP counters
    assert "bgremove_http_requests_total" not in worker_body

    # Calling start again in same process is idempotent (no port conflict)
    assert metrics_mod.start_worker_metrics_server(host="127.0.0.1", port=free_port) is True

    # Shutdown stops server and marks worker_up=0
    tasks._shutdown_worker_metrics_on_process_exit()
    assert metrics_mod.WORKER_UP._value.get() == 0.0


def test_postgresql_readiness_timeout_and_cleanup(monkeypatch):
    import time
    from app.main import _check_database_readiness

    closed = []

    class _SlowSession:
        bind = None

        def execute(self, *_a, **_kw):
            time.sleep(0.3)

        def close(self):
            closed.append(True)

    monkeypatch.setattr("app.main.SessionLocal", lambda: _SlowSession())
    assert _check_database_readiness(timeout_seconds=0.05) == "unavailable"
    # Give worker thread a moment to finish its finally block
    time.sleep(0.35)
    assert closed == [True]


def test_storage_readiness_local_and_s3(tmp_path, monkeypatch):
    from botocore.exceptions import BotoCoreError, ClientError
    from app.services.local_storage import LocalFilesystemStorage
    from app.services.s3_storage import S3ObjectStorage
    from app.services.storage_interface import StorageError

    # Local storage ready vs missing
    local = LocalFilesystemStorage(tmp_path)
    local.check_readiness()

    missing = LocalFilesystemStorage(tmp_path / "does_not_exist")
    with pytest.raises(StorageError):
        missing.check_readiness()

    # S3 HeadBucket scenarios
    fake_client = MagicMock()
    s3 = S3ObjectStorage(bucket="private-bucket", region="us-east-1", client=fake_client)
    s3.check_readiness()
    fake_client.head_bucket.assert_called_once_with(Bucket="private-bucket")

    fake_client.head_bucket.side_effect = ClientError(
        {"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadBucket"
    )
    with pytest.raises(StorageError, match="access denied"):
        s3.check_readiness()

    fake_client.head_bucket.side_effect = ClientError(
        {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket"
    )
    with pytest.raises(StorageError, match="bucket unavailable"):
        s3.check_readiness()

    fake_client.head_bucket.side_effect = BotoCoreError()
    with pytest.raises(StorageError, match="unreachable"):
        s3.check_readiness()
