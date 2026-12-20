from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import EmailStr
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


BASE_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    DB_HOST: str = "localhost"
    DB_PORT: int = 5434
    DB_NAME: str = "bg_remover"
    DB_USER: str = "postgres"
    DB_PASSWORD: str
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 10
    DB_SSL_MODE: Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"] | None = None
    DB_SSL_ROOT_CERT: str | None = None

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    REFRESH_COOKIE_NAME: str = "bgremove_refresh"
    REFRESH_COOKIE_SECURE: bool = False
    REFRESH_COOKIE_SAMESITE: str = "lax"
    REFRESH_COOKIE_PATH: str = "/auth"
    ENVIRONMENT: str = "development"
    FRONTEND_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173"
    GOOGLE_CLIENT_ID: str | None = None
    SMTP_HOST: str | None = None
    SMTP_PORT: int = 587
    SMTP_USERNAME: str | None = None
    SMTP_PASSWORD: str | None = None
    SMTP_FROM_EMAIL: EmailStr | None = None
    SMTP_USE_STARTTLS: bool = True
    SMTP_USE_SSL: bool = False
    SMTP_TIMEOUT_SECONDS: float = 10.0

    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_STORAGE_URI: str | None = None
    TRUSTED_PROXY_IPS: str = ""

    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_PASSWORD: str | None = None
    REDIS_SSL: bool = False
    CELERY_BROKER_DB: int = 0
    CELERY_RESULT_DB: int = 1
    RATE_LIMIT_REDIS_DB: int = 2
    CELERY_BROKER_URL: str | None = None
    CELERY_RESULT_BACKEND: str | None = None
    CELERY_TASK_DEFAULT_QUEUE: str = "bg_removal"
    CELERY_TASK_TIME_LIMIT_SECONDS: int = 300
    CELERY_TASK_SOFT_TIME_LIMIT_SECONDS: int = 240
    CELERY_RESULT_EXPIRES_SECONDS: int = 3600
    CELERY_WORKER_CONCURRENCY: int = 1
    WORKER_PRELOAD_MODEL: bool = True
    DEFAULT_REMOVAL_MODEL: Literal["inspyrenet", "birefnet", "birefnet_hr"] = "inspyrenet"
    AI_DEVICE: Literal["auto", "cpu", "cuda"] = "auto"
    GUEST_JOB_EXPIRE_MINUTES: int = 60
    STALE_JOB_TIMEOUT_SECONDS: int = 600
    STALE_JOB_RECOVERY_INTERVAL_SECONDS: int = 300
    QUEUED_JOB_RECONCILE_GRACE_SECONDS: int = 120
    QUEUED_JOB_RECONCILE_INTERVAL_SECONDS: int = 60
    QUEUED_JOB_RECONCILE_BATCH_SIZE: int = 50
    GUEST_CLEANUP_INTERVAL_SECONDS: int = 900
    CELERY_BEAT_TIMEZONE: str = "UTC"

    STORAGE_BACKEND: Literal["local", "s3"] = "local"
    STORAGE_ROOT: Path = BASE_DIR / "storage"
    S3_BUCKET: str | None = None
    S3_REGION: str = "us-east-1"
    S3_ENDPOINT_URL: str | None = None
    S3_ACCESS_KEY_ID: str | None = None
    S3_SECRET_ACCESS_KEY: str | None = None
    S3_SESSION_TOKEN: str | None = None
    S3_PREFIX: str = ""
    S3_ADDRESSING_STYLE: Literal["auto", "path", "virtual"] = "auto"
    S3_CONNECT_TIMEOUT_SECONDS: float = 5.0
    S3_READ_TIMEOUT_SECONDS: float = 30.0
    S3_READINESS_TIMEOUT_SECONDS: float = 2.0
    S3_MAX_ATTEMPTS: int = 3

    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: Literal["json", "text"] = "json"
    SERVICE_NAME: str = "bgremove-api"
    METRICS_ENABLED: bool = True
    METRICS_AUTH_TOKEN: str | None = None
    WORKER_METRICS_ENABLED: bool = True
    WORKER_METRICS_HOST: str = "0.0.0.0"
    WORKER_METRICS_PORT: int = 9100

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore"
    )

    @model_validator(mode="after")
    def validate_storage_settings(self) -> "Settings":
        if self.S3_PREFIX:
            normalized = self.S3_PREFIX.strip("/")
            if ".." in normalized.split("/") or "\\" in self.S3_PREFIX:
                raise ValueError("S3_PREFIX must not contain '..' or backslashes.")

        if self.S3_ENDPOINT_URL is not None and self.S3_ENDPOINT_URL.strip():
            endpoint = self.S3_ENDPOINT_URL.strip()
            if not (endpoint.startswith("https://") or endpoint.startswith("http://")):
                raise ValueError("S3_ENDPOINT_URL must start with 'http://' or 'https://'.")
            if self.ENVIRONMENT.strip().lower() == "production" and endpoint.startswith("http://"):
                raise ValueError("S3_ENDPOINT_URL must use HTTPS in production.")

        has_access_key = bool(self.S3_ACCESS_KEY_ID and self.S3_ACCESS_KEY_ID.strip())
        has_secret_key = bool(self.S3_SECRET_ACCESS_KEY and self.S3_SECRET_ACCESS_KEY.strip())
        if has_access_key != has_secret_key:
            raise ValueError(
                "S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY must both be set when using static credentials."
            )

        if self.STORAGE_BACKEND == "s3":
            if not self.S3_BUCKET or not self.S3_BUCKET.strip():
                raise ValueError("S3_BUCKET must be configured when STORAGE_BACKEND='s3'.")
            if not self.S3_REGION or not self.S3_REGION.strip():
                raise ValueError("S3_REGION must be configured when STORAGE_BACKEND='s3'.")

        return self

    @model_validator(mode="after")
    def validate_metrics_settings(self) -> "Settings":
        smtp_configured = any(
            value is not None
            for value in (self.SMTP_HOST, self.SMTP_USERNAME, self.SMTP_PASSWORD, self.SMTP_FROM_EMAIL)
        )
        if smtp_configured:
            if not self.SMTP_HOST or not self.SMTP_FROM_EMAIL:
                raise ValueError("SMTP_HOST and SMTP_FROM_EMAIL are required when SMTP is configured.")
            if bool(self.SMTP_USERNAME) != bool(self.SMTP_PASSWORD):
                raise ValueError("SMTP_USERNAME and SMTP_PASSWORD must be set together.")
            if self.SMTP_USE_STARTTLS == self.SMTP_USE_SSL:
                raise ValueError("Configure exactly one of SMTP_USE_STARTTLS or SMTP_USE_SSL.")
            if self.SMTP_PORT < 1 or self.SMTP_PORT > 65535:
                raise ValueError("SMTP_PORT must be between 1 and 65535.")
            if self.SMTP_TIMEOUT_SECONDS <= 0:
                raise ValueError("SMTP_TIMEOUT_SECONDS must be greater than zero.")

        if self.METRICS_AUTH_TOKEN is not None and not self.METRICS_AUTH_TOKEN.strip():
            raise ValueError(
                "METRICS_AUTH_TOKEN must not be empty or whitespace when explicitly configured."
            )

        if self.QUEUED_JOB_RECONCILE_GRACE_SECONDS < 1:
            raise ValueError("QUEUED_JOB_RECONCILE_GRACE_SECONDS must be at least 1.")
        if self.QUEUED_JOB_RECONCILE_INTERVAL_SECONDS < 1:
            raise ValueError("QUEUED_JOB_RECONCILE_INTERVAL_SECONDS must be at least 1.")
        if self.QUEUED_JOB_RECONCILE_BATCH_SIZE < 1:
            raise ValueError("QUEUED_JOB_RECONCILE_BATCH_SIZE must be at least 1.")
        if self.DB_POOL_SIZE < 1:
            raise ValueError("DB_POOL_SIZE must be at least 1.")
        if self.DB_MAX_OVERFLOW < 0:
            raise ValueError("DB_MAX_OVERFLOW must be 0 or greater.")

        return self

    @property
    def DATABASE_URL(self) -> URL:
        query: dict[str, str] = {}
        if self.DB_SSL_MODE:
            query["sslmode"] = self.DB_SSL_MODE
        if self.DB_SSL_ROOT_CERT:
            query["sslrootcert"] = self.DB_SSL_ROOT_CERT
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.DB_USER,
            password=self.DB_PASSWORD,
            host=self.DB_HOST,
            port=self.DB_PORT,
            database=self.DB_NAME,
            query=query,
        )

    @property
    def FRONTEND_ORIGIN_LIST(self) -> list[str]:
        return [origin.strip().rstrip("/") for origin in self.FRONTEND_ORIGINS.split(",") if origin.strip()]

    @property
    def COOKIE_SECURE(self) -> bool:
        return self.REFRESH_COOKIE_SECURE or self.ENVIRONMENT.lower() == "production"

    @property
    def PASSWORD_RESET_EMAIL_ENABLED(self) -> bool:
        return bool(self.SMTP_HOST and self.SMTP_FROM_EMAIL)

    def _build_redis_url(self, db: int) -> str:
        scheme = "rediss" if self.REDIS_SSL else "redis"
        auth = f":{self.REDIS_PASSWORD}@" if self.REDIS_PASSWORD else ""
        suffix = "?ssl_cert_reqs=CERT_REQUIRED" if self.REDIS_SSL else ""
        return f"{scheme}://{auth}{self.REDIS_HOST}:{self.REDIS_PORT}/{db}{suffix}"

    @property
    def EFFECTIVE_CELERY_BROKER_URL(self) -> str:
        return self.CELERY_BROKER_URL or self._build_redis_url(self.CELERY_BROKER_DB)

    @property
    def EFFECTIVE_CELERY_RESULT_BACKEND(self) -> str:
        return self.CELERY_RESULT_BACKEND or self._build_redis_url(self.CELERY_RESULT_DB)

    @property
    def EFFECTIVE_RATE_LIMIT_STORAGE_URI(self) -> str:
        return self.RATE_LIMIT_STORAGE_URI or self._build_redis_url(self.RATE_LIMIT_REDIS_DB)


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
