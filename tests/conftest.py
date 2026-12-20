import os

# Prevent pytest from inheriting developer database or Redis endpoints from the
# shell or backend .env file. Tests that need PostgreSQL must opt into a
# dedicated loopback-only database explicitly.
os.environ.update(
    {
        "DB_HOST": "127.0.0.1",
        "DB_PORT": "1",
        "DB_NAME": "bg_remover_test",
        "DB_USER": "pytest",
        "DB_PASSWORD": "pytest-only",
        "DB_SSL_MODE": "disable",
        "JWT_SECRET_KEY": "pytest-only-secret-key-with-at-least-32-bytes",
        "ENVIRONMENT": "test",
        "STORAGE_BACKEND": "local",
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

from app.core.rate_limiter import limiter  # noqa: E402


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
