import os

# Prevent pytest from inheriting developer database or Redis endpoints from the
# shell or backend .env file. Tests that need PostgreSQL must opt into a
# dedicated loopback-only database explicitly.
os.environ.update(
    {
        "DATABASE_URL": "",
        "DIRECT_DATABASE_URL": "",
        "DB_HOST": "127.0.0.1",
        "DB_PORT": "1",
        "DB_NAME": "bg_remover_test",
        "DB_USER": "pytest",
        "DB_PASSWORD": "pytest-only",
        "DB_SSL_MODE": "disable",
        "JWT_SECRET_KEY": "pytest-only-secret-key-with-at-least-32-bytes",
        "ENVIRONMENT": "test",
        "STORAGE_BACKEND": "local",
        "S3_BUCKET": "",
        "S3_ENDPOINT_URL": "",
        "S3_ACCESS_KEY_ID": "",
        "S3_SECRET_ACCESS_KEY": "",
        "S3_SESSION_TOKEN": "",
        "RATE_LIMIT_STORAGE_URI": "memory://",
        "REDIS_HOST": "127.0.0.1",
        "REDIS_PORT": "1",
        "REDIS_PASSWORD": "",
        "REDIS_SSL": "false",
        "CELERY_BROKER_URL": "memory://",
        "CELERY_RESULT_BACKEND": "cache+memory://",
    }
)

import pytest  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.rate_limiter import limiter  # noqa: E402


def assert_no_live_cloud_targets(
    database_url: object,
    migration_url: object,
    *,
    allow_live_cloud: bool = False,
) -> None:
    """Fail closed if pytest resolves a live Neon host or non-test database name."""
    if allow_live_cloud:
        return

    for label, raw_url in (("DATABASE_URL", database_url), ("MIGRATION_DATABASE_URL", migration_url)):
        text_url = str(raw_url or "").strip()
        if not text_url or text_url.startswith("sqlite"):
            continue
        parsed = make_url(text_url)
        host = (parsed.host or "").lower()
        dbname = (parsed.database or "").lower()
        if "neon.tech" in host or "-pooler." in host:
            raise RuntimeError(f"Unsafe live Neon host detected in {label} during pytest.")
        if host not in ("127.0.0.1", "localhost", "::1", ""):
            raise RuntimeError(f"Non-loopback database host detected in {label} during pytest.")
        if dbname and not dbname.endswith("_test") and "test" not in dbname:
            raise RuntimeError(f"Non-test database name detected in {label} during pytest.")


@pytest.fixture(scope="session", autouse=True)
def enforce_cloud_test_isolation():
    """Ensure the test session never silently targets live Neon or live S3/B2."""
    allow_live = os.environ.get("ALLOW_LIVE_CLOUD_TESTS") == "1"
    assert_no_live_cloud_targets(
        settings.DATABASE_URL,
        settings.MIGRATION_DATABASE_URL,
        allow_live_cloud=allow_live,
    )


@pytest.fixture
def isolated_sqlite_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db.database import Base, get_db
    from app.main import app

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    try:
        yield session_factory
    finally:
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    """Ensure rate-limit counters are isolated between tests."""
    limiter.reset()
    yield
    limiter.reset()
