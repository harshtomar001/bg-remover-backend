"""FE-31 local configuration & compatibility tests for Neon PostgreSQL + Cloudflare R2."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_neon_dual_url_and_pgbouncer_detection():
    pooled = "postgresql://user:pass@ep-cool-123-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
    direct = "postgresql://user:pass@ep-cool-123.us-east-2.aws.neon.tech/neondb?sslmode=require"

    s = Settings(
        _env_file=None,
        JWT_SECRET_KEY="x" * 32,
        DATABASE_URL=pooled,
        DIRECT_DATABASE_URL=direct,
    )
    assert s.DATABASE_URL == (
        "postgresql+psycopg://user:pass@ep-cool-123-pooler.us-east-2.aws.neon.tech/neondb?sslmode=require"
    )
    assert s.MIGRATION_DATABASE_URL == (
        "postgresql+psycopg://user:pass@ep-cool-123.us-east-2.aws.neon.tech/neondb?sslmode=require"
    )
    assert s.IS_POOLED_DB is True


def test_postgres_scheme_normalization_and_non_pooled_default():
    s = Settings(
        _env_file=None,
        JWT_SECRET_KEY="x" * 32,
        DATABASE_URL="postgres://u:p@localhost:5432/bg_remover",
        DIRECT_DATABASE_URL=None,
    )
    assert s.DATABASE_URL == "postgresql+psycopg://u:p@localhost:5432/bg_remover"
    assert s.MIGRATION_DATABASE_URL == s.DATABASE_URL
    assert s.IS_POOLED_DB is False


def test_cloudflare_r2_configuration_accepted_and_http_rejected_in_prod():
    s = Settings(
        _env_file=None,
        DB_PASSWORD="secret",
        JWT_SECRET_KEY="x" * 32,
        ENVIRONMENT="production",
        STORAGE_BACKEND="s3",
        S3_BUCKET="bgremove-r2-private",
        S3_REGION="auto",
        S3_ENDPOINT_URL="https://0123456789abcdef.r2.cloudflarestorage.com",
        S3_ACCESS_KEY_ID="r2-key",
        S3_SECRET_ACCESS_KEY="r2-secret",
        S3_ADDRESSING_STYLE="path",
    )
    assert s.S3_REGION == "auto"

    with pytest.raises(ValidationError, match="HTTPS"):
        Settings(
            _env_file=None,
            DB_PASSWORD="secret",
            JWT_SECRET_KEY="x" * 32,
            ENVIRONMENT="production",
            STORAGE_BACKEND="s3",
            S3_BUCKET="bgremove-r2-private",
            S3_REGION="auto",
            S3_ENDPOINT_URL="http://insecure.r2.cloudflarestorage.com",
            S3_ACCESS_KEY_ID="r2-key",
            S3_SECRET_ACCESS_KEY="r2-secret",
        )
