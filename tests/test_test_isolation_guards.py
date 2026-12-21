"""Regression tests verifying pytest isolation from live Neon and B2 credentials."""

import pytest
from sqlalchemy.engine import make_url

from app.core.config import Settings, settings
from tests.conftest import assert_no_live_cloud_targets


def test_pytest_does_not_inherit_live_neon_or_b2_settings():
    db_url = make_url(str(settings.DATABASE_URL))
    mig_url = make_url(str(settings.MIGRATION_DATABASE_URL))

    assert db_url.host == "127.0.0.1"
    assert db_url.database == "bg_remover_test"
    assert mig_url.host == "127.0.0.1"
    assert mig_url.database == "bg_remover_test"
    assert "neon.tech" not in (db_url.host or "")
    assert "neon.tech" not in (mig_url.host or "")

    assert settings.STORAGE_BACKEND == "local"
    assert not settings.S3_BUCKET
    assert not settings.S3_ENDPOINT_URL
    assert not settings.S3_ACCESS_KEY_ID
    assert not settings.S3_SECRET_ACCESS_KEY


def test_isolation_guard_rejects_neon_and_non_test_databases():
    secret_pw = "super-secret-password-value"
    with pytest.raises(RuntimeError, match="Unsafe live Neon host") as exc_info:
        assert_no_live_cloud_targets(
            f"postgresql+psycopg://user:{secret_pw}@ep-example-pooler.aws.neon.tech/neondb",
            "sqlite:///tmp/test.db",
        )
    assert secret_pw not in str(exc_info.value)

    with pytest.raises(RuntimeError, match="Non-loopback database host"):
        assert_no_live_cloud_targets(
            "sqlite:///tmp/test.db",
            "postgresql+psycopg://user:pw@db.internal.example.com/bg_remover_test",
        )

    with pytest.raises(RuntimeError, match="Non-test database name"):
        assert_no_live_cloud_targets(
            "postgresql+psycopg://user:pw@127.0.0.1:5432/neondb",
            "sqlite:///tmp/test.db",
        )


def test_settings_with_sentinel_dotenv_does_not_inherit_cloud_values(tmp_path):
    """Verify conftest os.environ overrides take precedence over .env sentinel cloud values."""
    sentinel_env = tmp_path / ".env"
    sentinel_env.write_text(
        "\n".join(
            [
                "DATABASE_URL=postgresql+psycopg://sentinel:pw@ep-sentinel-pooler.aws.neon.tech/neondb?sslmode=require",
                "DIRECT_DATABASE_URL=postgresql+psycopg://sentinel:pw@ep-sentinel.aws.neon.tech/neondb?sslmode=require",
                "STORAGE_BACKEND=s3",
                "S3_BUCKET=sentinel-b2-bucket",
                "S3_REGION=us-east-005",
                "S3_ENDPOINT_URL=https://s3.us-east-005.backblazeb2.com",
                "S3_ACCESS_KEY_ID=sentinel-access-key",
                "S3_SECRET_ACCESS_KEY=sentinel-secret-key",
            ]
        ),
        encoding="utf-8",
    )

    loaded = Settings(_env_file=sentinel_env)
    db_url = make_url(str(loaded.DATABASE_URL))
    mig_url = make_url(str(loaded.MIGRATION_DATABASE_URL))

    assert db_url.host == "127.0.0.1"
    assert db_url.database == "bg_remover_test"
    assert mig_url.host == "127.0.0.1"
    assert mig_url.database == "bg_remover_test"
    assert "neon.tech" not in (db_url.host or "")
    assert "neon.tech" not in (mig_url.host or "")
    assert loaded.STORAGE_BACKEND == "local"
    assert not loaded.S3_BUCKET
    assert not loaded.S3_ENDPOINT_URL
    assert not loaded.S3_ACCESS_KEY_ID
    assert not loaded.S3_SECRET_ACCESS_KEY
    assert_no_live_cloud_targets(loaded.DATABASE_URL, loaded.MIGRATION_DATABASE_URL)
