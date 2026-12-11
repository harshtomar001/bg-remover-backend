import io
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from slowapi.errors import RateLimitExceeded
from starlette.requests import Request

from app.api.dependencies import get_optional_current_user
from app.api.routes import auth as auth_routes
from app.api.routes import remove_background as remove_background_routes
from app.core.config import settings
from app.core.rate_limiter import (
    get_client_ip,
    limiter,
    rate_limit_exceeded_handler,
)
from app.db.database import get_db
from app.services.auth_service import (
    EmailAlreadyRegisteredError,
    InvalidCredentialsError,
)
from app.services.google_auth_service import GoogleTokenVerificationError

ALLOWED_ORIGIN = "http://localhost:5173"


def _make_png_bytes() -> bytes:
    buffer = io.BytesIO()
    image = Image.new("RGB", (16, 16), color=(100, 140, 200))
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class _FakeModel:
    def remove_background(self, image: Image.Image) -> Image.Image:
        return Image.new("RGBA", image.size, color=(255, 0, 0, 128))


@pytest.fixture
def rate_limit_app(monkeypatch):
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
    app.include_router(auth_routes.router)
    app.include_router(remove_background_routes.router, prefix="/api/v1")

    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_optional_current_user] = lambda: None

    monkeypatch.setattr(
        remove_background_routes,
        "stage_and_create_job",
        lambda *_args, **kwargs: (
            SimpleNamespace(
                id=uuid.uuid4(),
                status="pending",
                input_storage_key="guests/fake/original.png",
            ),
            None if kwargs.get("user_id") is not None else "guest-token",
        ),
    )
    monkeypatch.setattr(
        remove_background_routes.process_background_removal,
        "apply_async",
        lambda args, task_id: SimpleNamespace(id=task_id),
    )
    monkeypatch.setattr(
        remove_background_routes,
        "mark_job_queued",
        lambda _db, job, _task_id: setattr(job, "status", "queued") or job,
    )

    yield app

    app.dependency_overrides.clear()


@pytest.fixture
def client(rate_limit_app):
    with TestClient(rate_limit_app) as test_client:
        yield test_client


def _assert_rate_limited(response) -> None:
    assert response.status_code == 429
    assert "Retry-After" in response.headers
    retry_after = int(response.headers["Retry-After"])
    assert retry_after >= 1
    body = response.json()
    assert "detail" in body
    assert isinstance(body["detail"], str) and len(body["detail"]) > 0


# --------------------------------------------------
# Authentication Endpoint Rate Limits
# --------------------------------------------------


def test_login_rate_limit_allows_five_then_returns_429(client, monkeypatch):
    monkeypatch.setattr(
        auth_routes,
        "authenticate_password_user",
        lambda _db, _creds: (_ for _ in ()).throw(InvalidCredentialsError()),
    )

    payload = {"email": "user@example.com", "password": "wrong-password"}
    headers = {"Origin": ALLOWED_ORIGIN}

    for _ in range(5):
        response = client.post("/auth/login", json=payload, headers=headers)
        assert response.status_code == 401

    blocked = client.post("/auth/login", json=payload, headers=headers)
    _assert_rate_limited(blocked)


def test_register_rate_limit_allows_three_then_returns_429(client, monkeypatch):
    monkeypatch.setattr(
        auth_routes,
        "register_user",
        lambda _db, _data: (_ for _ in ()).throw(EmailAlreadyRegisteredError()),
    )

    payload = {
        "name": "Test User",
        "email": "test@example.com",
        "password": "StrongPassword123",
    }

    for _ in range(3):
        response = client.post("/auth/register", json=payload)
        assert response.status_code == 409

    blocked = client.post("/auth/register", json=payload)
    _assert_rate_limited(blocked)


def test_google_login_rate_limit_allows_ten_then_returns_429(client, monkeypatch):
    monkeypatch.setattr(
        auth_routes,
        "verify_google_token",
        lambda _cred: (_ for _ in ()).throw(GoogleTokenVerificationError()),
    )

    payload = {"credential": "fake-google-credential"}
    headers = {"Origin": ALLOWED_ORIGIN}

    for _ in range(10):
        response = client.post("/auth/google", json=payload, headers=headers)
        assert response.status_code == 401

    blocked = client.post("/auth/google", json=payload, headers=headers)
    _assert_rate_limited(blocked)


# --------------------------------------------------
# Background Removal Rate Limits (Guest vs Authenticated)
# --------------------------------------------------


def test_remove_background_guest_rate_limit_ten_per_minute(client):
    png_bytes = _make_png_bytes()

    for _ in range(10):
        response = client.post(
            "/api/v1/remove-background",
            files={"file": ("sample.png", png_bytes, "image/png")},
        )
        assert response.status_code == 202

    blocked = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", png_bytes, "image/png")},
    )
    _assert_rate_limited(blocked)


def test_remove_background_authenticated_rate_limit_thirty_per_minute(rate_limit_app, client):
    user = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    rate_limit_app.dependency_overrides[get_optional_current_user] = lambda: user
    png_bytes = _make_png_bytes()

    for _ in range(30):
        response = client.post(
            "/api/v1/remove-background",
            files={"file": ("sample.png", png_bytes, "image/png")},
        )
        assert response.status_code == 202

    blocked = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", png_bytes, "image/png")},
    )
    _assert_rate_limited(blocked)


def test_different_authenticated_users_have_independent_limits(rate_limit_app, client):
    user_a = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    user_b = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    png_bytes = _make_png_bytes()

    rate_limit_app.dependency_overrides[get_optional_current_user] = lambda: user_a
    for _ in range(30):
        resp = client.post(
            "/api/v1/remove-background",
            files={"file": ("sample.png", png_bytes, "image/png")},
        )
        assert resp.status_code == 202

    blocked_a = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", png_bytes, "image/png")},
    )
    _assert_rate_limited(blocked_a)

    # Switching to user B on the same IP must not be affected by user A's limit.
    rate_limit_app.dependency_overrides[get_optional_current_user] = lambda: user_b
    resp_b = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", png_bytes, "image/png")},
    )
    assert resp_b.status_code == 202


def test_guest_and_authenticated_identities_are_not_mixed(rate_limit_app, client):
    user = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    png_bytes = _make_png_bytes()

    # Exhaust guest IP limit (10/min).
    rate_limit_app.dependency_overrides[get_optional_current_user] = lambda: None
    for _ in range(10):
        assert (
            client.post(
                "/api/v1/remove-background",
                files={"file": ("sample.png", png_bytes, "image/png")},
            ).status_code
            == 202
        )

    blocked_guest = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", png_bytes, "image/png")},
    )
    _assert_rate_limited(blocked_guest)

    # Authenticated user from the same IP still has their own 30/min bucket.
    rate_limit_app.dependency_overrides[get_optional_current_user] = lambda: user
    assert (
        client.post(
            "/api/v1/remove-background",
            files={"file": ("sample.png", png_bytes, "image/png")},
        ).status_code
        == 202
    )


def test_arbitrary_client_headers_do_not_bypass_identity(rate_limit_app, client):
    png_bytes = _make_png_bytes()

    for idx in range(10):
        resp = client.post(
            "/api/v1/remove-background",
            files={"file": ("sample.png", png_bytes, "image/png")},
            headers={
                "X-User-ID": str(uuid.uuid4()),
                "X-Forwarded-User": f"spoofed-{idx}",
                "X-Forwarded-For": f"203.0.113.{idx + 1}",
            },
        )
        assert resp.status_code == 202

    blocked = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", png_bytes, "image/png")},
        headers={
            "X-User-ID": str(uuid.uuid4()),
            "X-Forwarded-User": "spoofed-new",
            "X-Forwarded-For": "203.0.113.200",
        },
    )
    _assert_rate_limited(blocked)


# --------------------------------------------------
# Client IP & Trusted Proxy Resolution
# --------------------------------------------------


def _make_request(client_host: str, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("ascii"), v.encode("ascii"))
        for k, v in (headers or {}).items()
    ]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": raw_headers,
            "client": (client_host, 12345),
        }
    )


def test_untrusted_proxy_ignores_forwarded_headers(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "")
    req = _make_request("198.51.100.10", {"X-Forwarded-For": "203.0.113.5"})
    assert get_client_ip(req) == "198.51.100.10"


def test_trusted_proxy_uses_rightmost_untrusted_ip(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1,10.0.0.0/8")
    # Client spoofed 1.1.1.1 on the left; proxy appended real client 198.51.100.77 and internal hop 10.0.0.5
    req = _make_request("10.0.0.2", {"X-Forwarded-For": "1.1.1.1, 198.51.100.77, 10.0.0.5"})
    assert get_client_ip(req) == "198.51.100.77"


def test_rate_limit_storage_failure_fails_closed_without_leaking_internals(client, monkeypatch):
    def _broken_hit(*_args, **_kwargs):
        raise RuntimeError("secret-db-path /var/lib/redis/internal")

    monkeypatch.setattr(limiter.limiter, "hit", _broken_hit)

    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", _make_png_bytes(), "image/png")},
    )
    assert response.status_code == 503
    body = response.json()
    assert "secret-db-path" not in body["detail"]
    assert "/var/lib" not in body["detail"]
