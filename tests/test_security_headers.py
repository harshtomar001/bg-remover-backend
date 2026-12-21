import io
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from PIL import Image
from slowapi.errors import RateLimitExceeded

from app.api.dependencies import get_optional_current_user
from app.api.routes import auth as auth_routes
from app.api.routes import remove_background as remove_background_routes
from app.core.config import settings
from app.core.rate_limiter import limiter, rate_limit_exceeded_handler
from app.core.security_headers import install_security_headers
from app.db.database import get_db
from app.main import app as main_app
from app.services.auth_service import InvalidCredentialsError

EXPECTED_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
}


class _FakeModel:
    def remove_background(self, image: Image.Image) -> Image.Image:
        return Image.new("RGBA", image.size, color=(255, 0, 0, 128))


def _make_png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), color=(10, 20, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _assert_security_headers_once(response) -> None:
    for header_name, expected_value in EXPECTED_HEADERS.items():
        values = response.headers.get_list(header_name)
        assert len(values) == 1, f"Expected {header_name} once, got {values}"
        assert values[0] == expected_value


@pytest.fixture
def isolated_app(monkeypatch):
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Image-ID"],
    )
    install_security_headers(app)

    @app.get("/ok")
    def ok_route():
        return {"status": "ok"}

    @app.get("/error-500")
    def error_500_route():
        raise HTTPException(status_code=500, detail="Simulated application error")

    @app.get("/unhandled-500")
    def unhandled_500_route():
        raise RuntimeError("Unhandled secret /var/internal/path/db_password")

    app.include_router(auth_routes.router)
    app.include_router(remove_background_routes.router, prefix="/api/v1")

    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_optional_current_user] = lambda: None

    monkeypatch.setattr(
        remove_background_routes,
        "stage_and_create_job",
        lambda *_args, **kwargs: (
            SimpleNamespace(
                id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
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
def client(isolated_app):
    with TestClient(isolated_app) as test_client:
        yield test_client


# --------------------------------------------------
# Required Security Headers Across Response Statuses
# --------------------------------------------------


def test_successful_response_contains_security_headers(client):
    response = client.get("/ok")
    assert response.status_code == 200
    _assert_security_headers_once(response)


def test_http_400_response_contains_security_headers(client):
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("empty.png", b"", "image/png")},
    )
    assert response.status_code == 400
    assert response.json() == {"detail": "The uploaded file is empty."}
    _assert_security_headers_once(response)


def test_http_401_response_contains_security_headers(client, monkeypatch):
    monkeypatch.setattr(
        auth_routes,
        "authenticate_password_user",
        lambda _db, _creds: (_ for _ in ()).throw(InvalidCredentialsError()),
    )
    response = client.post(
        "/auth/login",
        json={"email": "user@example.com", "password": "wrong"},
        headers={"Origin": "http://localhost:5173"},
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid email or password."}
    _assert_security_headers_once(response)


def test_http_404_response_contains_security_headers(client):
    response = client.get("/does-not-exist")
    assert response.status_code == 404
    _assert_security_headers_once(response)


def test_http_429_rate_limit_response_contains_security_headers_and_retry_after(client, monkeypatch):
    monkeypatch.setattr(
        auth_routes,
        "authenticate_password_user",
        lambda _db, _creds: (_ for _ in ()).throw(InvalidCredentialsError()),
    )
    headers = {"Origin": "http://localhost:5173"}
    payload = {"email": "user@example.com", "password": "wrong"}

    for _ in range(5):
        client.post("/auth/login", json=payload, headers=headers)

    blocked = client.post("/auth/login", json=payload, headers=headers)
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.json() == {"detail": "Rate limit exceeded. Please try again later."}
    _assert_security_headers_once(blocked)


def test_http_500_response_contains_security_headers(client):
    response = client.get("/error-500")
    assert response.status_code == 500
    assert response.json() == {"detail": "Simulated application error"}
    _assert_security_headers_once(response)


# --------------------------------------------------
# HSTS Behavior
# --------------------------------------------------


def test_development_http_does_not_emit_hsts(client, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    response = client.get("/ok")
    assert response.status_code == 200
    assert "strict-transport-security" not in response.headers


def test_production_http_does_not_emit_hsts(client, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "")
    response = client.get("/ok")
    assert response.status_code == 200
    assert "strict-transport-security" not in response.headers


def test_production_https_emits_hsts(isolated_app, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    with TestClient(isolated_app, base_url="https://testserver") as https_client:
        response = https_client.get("/ok")
    assert response.status_code == 200
    values = response.headers.get_list("strict-transport-security")
    assert values == ["max-age=31536000"]


def test_untrusted_forwarded_proto_cannot_enable_hsts_over_http(isolated_app, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "")
    with TestClient(isolated_app, client=("198.51.100.10", 12345)) as http_client:
        response = http_client.get("/ok", headers={"X-Forwarded-Proto": "https"})
    assert response.status_code == 200
    assert "strict-transport-security" not in response.headers


def test_trusted_proxy_https_forwarded_proto_enables_hsts_in_production(isolated_app, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "TRUSTED_PROXY_IPS", "127.0.0.1")
    with TestClient(isolated_app, client=("127.0.0.1", 12345)) as proxy_client:
        response = proxy_client.get("/ok", headers={"X-Forwarded-Proto": "https"})
    assert response.status_code == 200
    assert response.headers.get_list("strict-transport-security") == ["max-age=31536000"]


# --------------------------------------------------
# Middleware Compatibility & Main App Wiring
# --------------------------------------------------


def test_cors_preflight_works_and_includes_security_headers(client):
    response = client.options(
        "/api/v1/remove-background",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:5173"
    _assert_security_headers_once(response)


def test_x_image_id_header_preserved_for_authenticated_upload(isolated_app, client):
    isolated_app.dependency_overrides[get_optional_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(),
        is_active=True,
    )
    response = client.post(
        "/api/v1/remove-background",
        files={"file": ("sample.png", _make_png_bytes(), "image/png")},
    )
    assert response.status_code == 202
    assert response.json()["job_id"] == "11111111-1111-1111-1111-111111111111"
    _assert_security_headers_once(response)


def test_main_app_has_security_headers_middleware_registered():
    with TestClient(main_app) as main_client:
        response = main_client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}
    _assert_security_headers_once(response)


def test_unhandled_runtime_error_500_contains_security_headers_without_trace(isolated_app):
    with TestClient(isolated_app, raise_server_exceptions=False) as err_client:
        response = err_client.get("/unhandled-500")

    assert response.status_code == 500
    _assert_security_headers_once(response)
    assert "RuntimeError" not in response.text
    assert "/var/internal/path" not in response.text
    assert "Traceback" not in response.text


def test_unhandled_runtime_error_500_in_production_https_emits_all_four_headers(
    isolated_app,
    monkeypatch,
):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    with TestClient(
        isolated_app,
        base_url="https://testserver",
        raise_server_exceptions=False,
    ) as https_err_client:
        response = https_err_client.get("/unhandled-500")

    assert response.status_code == 500
    _assert_security_headers_once(response)
    assert response.headers.get_list("strict-transport-security") == ["max-age=31536000"]
    assert "RuntimeError" not in response.text
    assert "/var/internal/path" not in response.text


def test_main_app_unhandled_runtime_error_500_has_security_headers(monkeypatch):
    def _raise_unhandled():
        raise RuntimeError("Sensitive /internal/main_app/secret")

    main_app.add_api_route("/_test_unhandled_500", _raise_unhandled, methods=["GET"])
    try:
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        monkeypatch.setattr(settings, "METRICS_AUTH_TOKEN", "test-metrics-token")
        with TestClient(
            main_app,
            base_url="https://testserver",
            raise_server_exceptions=False,
        ) as main_client:
            response = main_client.get("/_test_unhandled_500")

        assert response.status_code == 500
        _assert_security_headers_once(response)
        assert response.headers.get_list("strict-transport-security") == ["max-age=31536000"]
        assert "RuntimeError" not in response.text
        assert "/internal/main_app" not in response.text
        assert "Traceback" not in response.text
    finally:
        main_app.router.routes[:] = [
            route
            for route in main_app.router.routes
            if getattr(route, "path", None) != "/_test_unhandled_500"
        ]
