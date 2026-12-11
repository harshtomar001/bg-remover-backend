from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import settings
from app.core.rate_limiter import _is_trusted_proxy, _parse_trusted_networks

HSTS_HEADER_VALUE = "max-age=31536000"


def _is_https_request(scope: Scope) -> bool:
    """
    Determine whether the incoming HTTP request arrived over HTTPS.

    Direct TLS connections report ``scope["scheme"] == "https"``.
    ``X-Forwarded-Proto`` is only consulted when the direct socket peer belongs
    to ``settings.TRUSTED_PROXY_IPS``.
    """
    if (scope.get("scheme") or "").lower() == "https":
        return True

    client = scope.get("client")
    direct_ip = client[0] if client and len(client) > 0 else ""
    if not direct_ip:
        return False

    trusted_networks = _parse_trusted_networks(settings.TRUSTED_PROXY_IPS)
    if not trusted_networks or not _is_trusted_proxy(direct_ip, trusted_networks):
        return False

    raw_proto = Headers(scope=scope).get("x-forwarded-proto", "")
    if not raw_proto:
        return False

    # Use the rightmost value added by the trusted reverse proxy.
    effective_proto = raw_proto.split(",")[-1].strip().lower()
    return effective_proto == "https"


class SecurityHeadersMiddleware:
    """
    Pure ASGI middleware that attaches standard HTTP security response headers.

    - Always sets X-Content-Type-Options, X-Frame-Options, and Referrer-Policy.
    - Sets Strict-Transport-Security only in production on verified HTTPS requests.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        include_hsts = (
            settings.ENVIRONMENT.lower() == "production"
            and _is_https_request(scope)
        )

        async def send_with_security_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
                if include_hsts:
                    headers["Strict-Transport-Security"] = HSTS_HEADER_VALUE
            await send(message)

        await self.app(scope, receive, send_with_security_headers)


def install_security_headers(app: FastAPI) -> None:
    """
    Wrap the FastAPI middleware stack at its outer ASGI boundary so security
    headers are applied even to HTTP 500 responses produced by Starlette's
    ServerErrorMiddleware, while preserving the FastAPI `app` instance,
    lifespan, state, and dependency_overrides.
    """
    original_build = app.build_middleware_stack

    def _build_with_security_headers() -> ASGIApp:
        return SecurityHeadersMiddleware(original_build())

    app.build_middleware_stack = _build_with_security_headers  # type: ignore[method-assign]
    app.middleware_stack = None
