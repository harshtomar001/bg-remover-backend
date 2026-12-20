from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.core.rate_limiter import get_client_ip
from app.core.security_headers import _is_https_request
from app.db.database import engine as app_engine
from app.worker import tasks as worker_tasks

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_ROOT.parent
UI_ROOT = REPO_ROOT / "bg_remover_ui"


# --------------------------------------------------
# Group A: Database pool settings & prefork safety
# --------------------------------------------------


def test_db_pool_defaults_and_production_overrides(monkeypatch):
    default_cfg = Settings(DB_PASSWORD="pw", JWT_SECRET_KEY="jwt-secret", _env_file=None)
    assert default_cfg.DB_POOL_SIZE == 5
    assert default_cfg.DB_MAX_OVERFLOW == 10
    assert default_cfg.REDIS_SSL is False

    prod_cfg = Settings(
        DB_PASSWORD="pw",
        JWT_SECRET_KEY="jwt-secret",
        DB_POOL_SIZE=3,
        DB_MAX_OVERFLOW=4,
        DB_SSL_MODE="require",
        CELERY_BROKER_URL=None,
        CELERY_RESULT_BACKEND=None,
        REDIS_SSL=True,
        REDIS_HOST="valkey.internal",
        REDIS_PORT=25061,
        REDIS_PASSWORD="secret",
        _env_file=None,
    )
    assert prod_cfg.DB_POOL_SIZE == 3
    assert prod_cfg.DB_MAX_OVERFLOW == 4
    assert prod_cfg.DATABASE_URL.query["sslmode"] == "require"
    assert prod_cfg.EFFECTIVE_CELERY_BROKER_URL.startswith("rediss://:secret@valkey.internal:25061/0")
    assert "ssl_cert_reqs=CERT_REQUIRED" in prod_cfg.EFFECTIVE_CELERY_BROKER_URL


@pytest.mark.parametrize(
    "kwargs",
    [
        {"DB_POOL_SIZE": 0},
        {"DB_POOL_SIZE": -1},
        {"DB_MAX_OVERFLOW": -1},
    ],
)
def test_invalid_db_pool_settings_rejected(kwargs):
    with pytest.raises(ValidationError):
        Settings(DB_PASSWORD="pw", JWT_SECRET_KEY="jwt-secret", _env_file=None, **kwargs)


def test_s3_http_endpoint_is_rejected_only_in_production():
    with pytest.raises(ValidationError, match="must use HTTPS in production"):
        Settings(
            DB_PASSWORD="pw",
            JWT_SECRET_KEY="jwt-secret",
            ENVIRONMENT="production",
            STORAGE_BACKEND="s3",
            S3_BUCKET="test-bucket",
            S3_ENDPOINT_URL="http://storage.internal",
            _env_file=None,
        )

    Settings(
        DB_PASSWORD="pw",
        JWT_SECRET_KEY="jwt-secret",
        ENVIRONMENT="development",
        STORAGE_BACKEND="s3",
        S3_BUCKET="test-bucket",
        S3_ENDPOINT_URL="http://localhost:9000",
        _env_file=None,
    )


def test_app_engine_uses_configured_pool_and_worker_init_disposes_inherited_pool(monkeypatch):
    assert app_engine.pool.size() >= 1

    dispose_mock = MagicMock()
    monkeypatch.setattr(worker_tasks, "engine", MagicMock(dispose=dispose_mock))
    monkeypatch.setattr(worker_tasks, "configure_logging", MagicMock())
    monkeypatch.setattr(worker_tasks, "start_worker_metrics_server", MagicMock())
    monkeypatch.setattr(worker_tasks.settings, "WORKER_PRELOAD_MODEL", False)

    worker_tasks._preload_default_model_on_process_init()
    dispose_mock.assert_called_once()


# --------------------------------------------------
# Group B: API VM Compose validation
# --------------------------------------------------


def test_api_compose_structure_and_isolation():
    data = yaml.safe_load((BACKEND_ROOT / "docker-compose.api.yml").read_text(encoding="utf-8"))
    services = data["services"]

    assert set(services.keys()) == {"api", "frontend", "prometheus"}
    for forbidden in ("db", "redis", "worker", "beat"):
        assert forbidden not in services

    api_env = services["api"]["environment"]
    assert api_env["STORAGE_BACKEND"] == "s3"
    assert api_env["WORKER_PRELOAD_MODEL"] == "false"
    assert "ports" not in services["api"]
    assert "depends_on" not in services["api"]
    assert services["prometheus"]["ports"] == ["127.0.0.1:9090:9090"]


def test_base_compose_binds_database_and_redis_to_loopback_only():
    data = yaml.safe_load((BACKEND_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    assert data["services"]["db"]["ports"] == ["127.0.0.1:5434:5432"]
    assert data["services"]["redis"]["ports"] == ["127.0.0.1:6379:6379"]


# --------------------------------------------------
# Group C: Worker VM Compose validation
# --------------------------------------------------


def test_worker_compose_structure_and_isolation():
    data = yaml.safe_load((BACKEND_ROOT / "docker-compose.worker.yml").read_text(encoding="utf-8"))
    services = data["services"]

    assert set(services.keys()) == {"worker", "beat"}
    for forbidden in ("db", "redis", "api", "frontend", "prometheus"):
        assert forbidden not in services

    worker_svc = services["worker"]
    assert "--concurrency=1" in worker_svc["command"]
    assert "bg_removal" in worker_svc["command"]
    assert worker_svc["environment"]["STORAGE_BACKEND"] == "s3"
    assert any(v.endswith(":/app/models:ro") for v in worker_svc["volumes"])
    assert worker_svc["ports"] == ["${WORKER_METRICS_BIND_IP:-127.0.0.1}:9100:9100"]


# --------------------------------------------------
# Group D: Cross-VM Prometheus configuration
# --------------------------------------------------


def test_prometheus_uses_vpc_private_ip_for_worker_scrape():
    prom = yaml.safe_load((BACKEND_ROOT / "ops" / "prometheus" / "prometheus.yml").read_text(encoding="utf-8"))
    jobs = {j["job_name"]: j for j in prom["scrape_configs"]}

    assert jobs["bgremove-api"]["static_configs"][0]["targets"] == ["api:8000"]
    worker_targets = jobs["bgremove-worker"]["static_configs"][0]["targets"]
    assert worker_targets == ["${WORKER_VPC_PRIVATE_IP}:9100"]
    assert "worker:9100" not in worker_targets


# --------------------------------------------------
# Group E: Nginx Cloudflare real-IP & backend proxy trust
# --------------------------------------------------


def test_nginx_conf_restricts_real_ip_to_cloudflare_cidrs():
    nginx_text = (UI_ROOT / "nginx.conf").read_text(encoding="utf-8")
    assert "real_ip_header CF-Connecting-IP;" in nginx_text
    assert "real_ip_recursive on;" in nginx_text
    assert "set_real_ip_from 173.245.48.0/20;" in nginx_text
    assert "set_real_ip_from 2400:cb00::/32;" in nginx_text
    assert "0.0.0.0/0" not in nginx_text
    assert "::/0" not in nginx_text
    assert "proxy_set_header X-Real-IP $remote_addr;" in nginx_text
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in nginx_text
    assert "proxy_set_header X-Forwarded-Proto $effective_forwarded_proto;" in nginx_text


def test_backend_proxy_trust_rejects_untrusted_spoofing_and_honours_nginx_hop(monkeypatch):
    from app.core import rate_limiter, security_headers

    monkeypatch.setattr(rate_limiter.settings, "TRUSTED_PROXY_IPS", "172.18.0.10")
    monkeypatch.setattr(security_headers.settings, "TRUSTED_PROXY_IPS", "172.18.0.10")

    def _make_request(peer_ip: str, headers: list[tuple[bytes, bytes]]):
        scope = {
            "type": "http",
            "scheme": "http",
            "method": "GET",
            "path": "/health",
            "headers": headers,
            "client": (peer_ip, 12345),
        }
        return SimpleRequest(scope), scope

    # Trusted Nginx hop -> restored client IP & HTTPS scheme honoured
    trusted_req, trusted_scope = _make_request(
        "172.18.0.10",
        [
            (b"x-real-ip", b"203.0.113.55"),
            (b"x-forwarded-for", b"203.0.113.55"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert get_client_ip(trusted_req) == "203.0.113.55"
    assert _is_https_request(trusted_scope) is True

    # Untrusted direct client spoofing headers -> ignored!
    untrusted_req, untrusted_scope = _make_request(
        "198.51.100.99",
        [
            (b"x-real-ip", b"10.0.0.1"),
            (b"x-forwarded-for", b"10.0.0.1"),
            (b"x-forwarded-proto", b"https"),
        ],
    )
    assert get_client_ip(untrusted_req) == "198.51.100.99"
    assert _is_https_request(untrusted_scope) is False


class SimpleRequest:
    def __init__(self, scope):
        from starlette.requests import Request
        self._req = Request(scope)

    def __getattr__(self, item):
        return getattr(self._req, item)
