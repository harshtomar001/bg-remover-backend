from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import re
import sys
import traceback
from typing import Any

from app.core.config import settings

REDACTED = "[REDACTED]"

_request_id_var: ContextVar[str | None] = ContextVar("bgremove_request_id", default=None)
_job_id_var: ContextVar[str | None] = ContextVar("bgremove_job_id", default=None)
_task_id_var: ContextVar[str | None] = ContextVar("bgremove_task_id", default=None)
_service_name_var: ContextVar[str | None] = ContextVar("bgremove_service_name", default=None)

_SENSITIVE_KEYS = frozenset({
    "authorization",
    "cookie",
    "set-cookie",
    "x-job-token",
    "access_token",
    "refresh_token",
    "password",
    "password_hash",
    "secret",
    "jwt_secret_key",
    "db_password",
    "redis_password",
    "s3_access_key_id",
    "s3_secret_access_key",
    "s3_session_token",
    "metrics_auth_token",
    "api_key",
    "token",
    "email",
    "signed_url",
    "image_bytes",
    "image_data",
    "base64",
})

_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|access_token|refresh_token|api_key|x-job-token|authorization|cookie|set-cookie|aws_secret_access_key|s3_secret_access_key|s3_access_key_id|s3_session_token)\b(\s*[=:]\s*)([^\s,;\"']+)"
)
_SIGNED_URL_PARAM_RE = re.compile(
    r"(?i)([?&](?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|Signature|token|access_token|auth)=)[^&\s]+"
)
_BASE64_DATA_URI_RE = re.compile(
    r"(?i)data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]+"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

_STANDARD_RECORD_ATTRS = frozenset({
    "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
    "levelname", "levelno", "lineno", "module", "msecs", "message", "msg", "name",
    "pathname", "process", "processName", "relativeCreated", "stack_info",
    "thread", "threadName", "taskName",
})


def set_request_id(request_id: str | None) -> None:
    _request_id_var.set(request_id)


def get_request_id() -> str | None:
    return _request_id_var.get()


def set_job_context(
    *,
    request_id: str | None = None,
    job_id: str | None = None,
    task_id: str | None = None,
) -> None:
    if request_id is not None:
        _request_id_var.set(request_id)
    if job_id is not None:
        _job_id_var.set(job_id)
    if task_id is not None:
        _task_id_var.set(task_id)


def clear_context() -> None:
    _request_id_var.set(None)
    _job_id_var.set(None)
    _task_id_var.set(None)


def set_service_name(service_name: str) -> None:
    _service_name_var.set(service_name)


def redact_sensitive_text(text: str) -> str:
    """Redact credentials, tokens, signed URL parameters, base64 images, and emails."""
    if not text:
        return text
    result = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
    result = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", result)
    result = _SIGNED_URL_PARAM_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", result)
    result = _BASE64_DATA_URI_RE.sub("data:image/redacted;base64,[REDACTED]", result)
    result = _EMAIL_RE.sub("[REDACTED_EMAIL]", result)
    return result


def redact_value(value: Any, *, key_name: str | None = None) -> Any:
    """Recursively redact sensitive dictionary keys and string values."""
    if key_name and key_name.lower().strip() in _SENSITIVE_KEYS:
        return REDACTED
    if isinstance(value, bytes):
        return f"<redacted {len(value)} bytes>"
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {str(k): redact_value(v, key_name=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(item) for item in value]
    return value


class JsonLogFormatter(logging.Formatter):
    """Structured JSON formatter with central correlation IDs and secret redaction."""

    def __init__(self, *, service_name: str | None = None) -> None:
        super().__init__()
        self._default_service = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "severity": record.levelname,
            "logger": record.name,
            "service": self._default_service or _service_name_var.get() or settings.SERVICE_NAME,
            "environment": settings.ENVIRONMENT,
            "message": redact_sensitive_text(record.getMessage()),
        }

        request_id = _request_id_var.get()
        if request_id:
            payload["request_id"] = request_id
        job_id = _job_id_var.get()
        if job_id:
            payload["job_id"] = job_id
        task_id = _task_id_var.get()
        if task_id:
            payload["task_id"] = task_id

        for key, value in record.__dict__.items():
            if key in _STANDARD_RECORD_ATTRS or key.startswith("_"):
                continue
            payload[key] = redact_value(value, key_name=key)

        if record.exc_info and record.exc_info[0] is not None:
            payload["exception_type"] = record.exc_info[0].__name__
            tb_lines = traceback.format_exception(*record.exc_info)
            payload["traceback"] = redact_sensitive_text("".join(tb_lines))

        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(*, service_name: str | None = None) -> None:
    """Configure root logger for stdout JSON (or text) output without dropping errors."""
    if service_name:
        set_service_name(service_name)

    level_name = (settings.LOG_LEVEL or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    handler = logging.StreamHandler(sys.stdout)
    if (settings.LOG_FORMAT or "json").lower() == "text":
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )
    else:
        handler.setFormatter(JsonLogFormatter(service_name=service_name))

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(level)
