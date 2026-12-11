import ipaddress
import logging
import math
import time
from typing import Iterable

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from limits import RateLimitItem, parse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

from app.api.dependencies import get_optional_current_user
from app.core.config import settings
from app.models.user import User

logger = logging.getLogger(__name__)

REMOVE_BACKGROUND_GUEST_LIMIT = parse("10/minute")
REMOVE_BACKGROUND_AUTHENTICATED_LIMIT = parse("30/minute")


def _parse_trusted_networks(raw_proxies: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in raw_proxies.split(","):
        candidate = entry.strip()
        if not candidate:
            continue
        try:
            networks.append(ipaddress.ip_network(candidate, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid trusted proxy network entry: %s", candidate)
    return tuple(networks)


def _is_trusted_proxy(ip_str: str, trusted_networks: Iterable[ipaddress.IPv4Network | ipaddress.IPv6Network]) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return any(addr in net for net in trusted_networks)


def get_client_ip(request: Request) -> str:
    """
    Resolve the client IP address safely.

    Forwarded headers (X-Forwarded-For / X-Real-IP) are ONLY consulted when the
    direct peer connection comes from an explicitly configured trusted proxy
    (TRUSTED_PROXY_IPS). Otherwise, the direct socket peer address is returned.
    When behind a trusted proxy, X-Forwarded-For is walked right-to-left to
    prevent spoofing via client-injected leftmost entries.
    """
    direct_ip = request.client.host if request.client and request.client.host else "127.0.0.1"
    trusted_networks = _parse_trusted_networks(settings.TRUSTED_PROXY_IPS)

    if not trusted_networks or not _is_trusted_proxy(direct_ip, trusted_networks):
        return direct_ip

    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        for candidate in reversed(parts):
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if not _is_trusted_proxy(candidate, trusted_networks):
                return candidate
        if parts:
            try:
                ipaddress.ip_address(parts[0])
                return parts[0]
            except ValueError:
                pass

    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        try:
            ipaddress.ip_address(real_ip)
            return real_ip
        except ValueError:
            pass

    return direct_ip


limiter = Limiter(
    key_func=get_client_ip,
    storage_uri=settings.EFFECTIVE_RATE_LIMIT_STORAGE_URI,
    enabled=settings.RATE_LIMIT_ENABLED,
    in_memory_fallback_enabled=False,
    swallow_errors=False,
)


def _compute_retry_after(limit_item: RateLimitItem, args: list[str]) -> int:
    try:
        window_stats = limiter.limiter.get_window_stats(limit_item, *args)
        remaining_seconds = math.ceil(window_stats.reset_time - time.time())
        return max(1, remaining_seconds)
    except Exception:
        return 60


def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Return a consistent HTTP 429 JSON response with a valid Retry-After header."""
    retry_after = 60
    view_rate_limit = getattr(request.state, "view_rate_limit", None)
    if view_rate_limit is not None:
        limit_item, args = view_rate_limit
        retry_after = _compute_retry_after(limit_item, args)

    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content={"detail": "Rate limit exceeded. Please try again later."},
        headers={"Retry-After": str(retry_after)},
    )


def enforce_remove_background_rate_limit(
    request: Request,
    current_user: User | None = Depends(get_optional_current_user),
) -> User | None:
    """
    Enforce separate rate limits for guest and authenticated background-removal requests.

    - Guest: 10 requests/minute keyed by client IP.
    - Authenticated: 30 requests/minute keyed by authenticated user ID.
    """
    if not limiter.enabled:
        return current_user

    if current_user is not None:
        limit_item = REMOVE_BACKGROUND_AUTHENTICATED_LIMIT
        identity_key = f"user:{current_user.id}"
        scope = "remove_background:authenticated"
    else:
        limit_item = REMOVE_BACKGROUND_GUEST_LIMIT
        identity_key = f"guest:{get_client_ip(request)}"
        scope = "remove_background:guest"

    args = [identity_key, scope]

    try:
        allowed = limiter.limiter.hit(limit_item, *args)
    except Exception as exc:
        logger.exception("Rate-limit storage error during background-removal check.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Rate limiting service is temporarily unavailable. Please try again.",
        ) from exc

    request.state.view_rate_limit = (limit_item, args)

    if not allowed:
        retry_after = _compute_retry_after(limit_item, args)
        logger.warning(
            "Rate limit exceeded for %s on %s",
            identity_key,
            scope,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    return current_user
