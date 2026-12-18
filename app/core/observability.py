import logging
import re
import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import clear_context, set_request_id
from app.core.metrics import (
    HTTP_ERRORS_TOTAL,
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_TOTAL,
)

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"
_VALID_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def resolve_request_id(raw_value: str | None) -> str:
    """Validate inbound X-Request-ID or generate a safe UUID4 correlation ID."""
    if raw_value:
        candidate = raw_value.strip()
        if _VALID_REQUEST_ID_RE.fullmatch(candidate):
            return candidate
    return str(uuid.uuid4())


class ObservabilityMiddleware:
    """
    Pure ASGI middleware providing request correlation (X-Request-ID),
    structured request logging, and bounded-label Prometheus HTTP metrics.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        inbound_id = Headers(scope=scope).get(REQUEST_ID_HEADER.lower())
        request_id = resolve_request_id(inbound_id)
        set_request_id(request_id)

        method = scope.get("method", "GET")
        status_code = 500
        start = time.monotonic()

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_seconds = max(0.0, time.monotonic() - start)
            route = scope.get("route")
            route_template = getattr(route, "path", None) or "__unmatched__"
            status_str = str(status_code)

            HTTP_REQUESTS_TOTAL.labels(
                method=method,
                route=route_template,
                status_code=status_str,
            ).inc()
            HTTP_REQUEST_DURATION_SECONDS.labels(
                method=method,
                route=route_template,
            ).observe(duration_seconds)
            if status_code >= 500:
                HTTP_ERRORS_TOTAL.labels(
                    method=method,
                    route=route_template,
                    status_code=status_str,
                ).inc()

            if route_template != "/metrics":
                logger.info(
                    "HTTP request completed",
                    extra={
                        "event": "http_request",
                        "method": method,
                        "route": route_template,
                        "status_code": status_code,
                        "duration_ms": round(duration_seconds * 1000, 2),
                    },
                )
            clear_context()
