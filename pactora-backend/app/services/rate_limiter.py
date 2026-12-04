"""
Production-Ready Redis-Backed Rate Limiter for NEXMEET.

Features:
- Atomic Redis Lua script counters shared across multiple FastAPI workers/instances
- Trusted-proxy-aware client IP extraction (never trusts arbitrary X-Forwarded-For)
- Explicit Redis outage policies per tier (auth, ai, api) — never silently disables protection
- Standard rate-limit response headers (X-RateLimit-Limit, X-RateLimit-Remaining, X-RateLimit-Reset, Retry-After)
- Privacy-preserving IP masking + AuditEvent violation logging
"""
import asyncio
from dataclasses import dataclass
import hashlib
import ipaddress
import math
import time
from typing import Any, Dict, Optional, Tuple
import uuid

from fastapi import HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse

from app.config import settings
from app.utils.logger import get_logger
from app.utils.redis_client import get_redis

logger = get_logger(__name__)

# Atomic Lua script: increments counter, sets PEXPIRE on creation, returns {count, pttl_ms}
_RATE_LIMIT_LUA = """
local current = redis.call("INCR", KEYS[1])
if current == 1 then
    redis.call("PEXPIRE", KEYS[1], ARGV[1])
end
local ttl = redis.call("PTTL", KEYS[1])
if ttl < 0 then
    redis.call("PEXPIRE", KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {current, ttl}
"""


@dataclass
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    reset_epoch: int
    retry_after: int
    current_count: int
    degraded: bool = False


def parse_rate_limit(spec: str) -> Tuple[int, int]:
    """Parse '<limit>/<window_seconds>' into (limit, window_seconds)."""
    try:
        parts = spec.strip().split("/", 1)
        limit = max(1, int(parts[0]))
        window = max(1, int(parts[1]))
        return limit, window
    except Exception:
        return 100, 60


def _is_ip_in_trusted_proxies(ip_str: str) -> bool:
    if not ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False

    for entry in settings.trusted_proxies_list:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            else:
                if addr == ipaddress.ip_address(entry):
                    return True
        except ValueError:
            continue
    return False


def get_client_ip_from_headers(direct_ip: Optional[str], headers: Dict[str, str]) -> str:
    """
    Extract client IP safely.
    Only honors X-Forwarded-For / X-Real-IP when the direct TCP peer is an explicitly trusted proxy.
    """
    peer = (direct_ip or "unknown").strip()
    if not _is_ip_in_trusted_proxies(peer):
        return peer

    xff = headers.get("x-forwarded-for", "")
    if xff:
        # Walk right-to-left skipping trusted proxies to find the first untrusted client IP
        candidates = [c.strip() for c in xff.split(",") if c.strip()]
        for candidate in reversed(candidates):
            try:
                ipaddress.ip_address(candidate)
            except ValueError:
                continue
            if not _is_ip_in_trusted_proxies(candidate):
                return candidate
        if candidates:
            return candidates[0]

    x_real = headers.get("x-real-ip", "").strip()
    if x_real:
        try:
            ipaddress.ip_address(x_real)
            return x_real
        except ValueError:
            pass

    return peer


def get_client_ip(request: Request) -> str:
    direct_ip = request.client.host if request.client else "unknown"
    headers = {k.lower(): v for k, v in request.headers.items()}
    return get_client_ip_from_headers(direct_ip, headers)


def get_ws_client_ip(websocket: WebSocket) -> str:
    direct_ip = websocket.client.host if websocket.client else "unknown"
    headers = {k.lower(): v for k, v in websocket.headers.items()}
    return get_client_ip_from_headers(direct_ip, headers)


def mask_ip(ip: str) -> str:
    """Mask IP address for privacy-compliant logging and admin display."""
    if not ip or ip == "unknown":
        return "unknown"
    try:
        addr = ipaddress.ip_address(ip)
        if isinstance(addr, ipaddress.IPv4Address):
            parts = ip.split(".")
            return f"{parts[0]}.{parts[1]}.{parts[2]}.xxx"
        parts = addr.exploded.split(":")
        return ":".join(parts[:3]) + ":xxxx:xxxx:xxxx:xxxx:xxxx"
    except ValueError:
        return "invalid"


def hash_ip(ip: str) -> str:
    return hashlib.sha256(f"{settings.SECRET_KEY}:{ip}".encode("utf-8")).hexdigest()[:16]


class _LocalFallbackLimiter:
    """Bounded in-process emergency limiter used ONLY during Redis outages when configured."""

    def __init__(self, max_keys: int = 10000):
        self._store: Dict[str, Tuple[int, float]] = {}
        self._lock = asyncio.Lock()
        self._max_keys = max_keys

    async def hit(self, key: str, limit: int, window_seconds: int) -> RateLimitResult:
        now = time.time()
        async with self._lock:
            if len(self._store) >= self._max_keys:
                expired = [k for k, (_, exp) in self._store.items() if exp <= now]
                for k in expired:
                    del self._store[k]
                if len(self._store) >= self._max_keys:
                    # Evict oldest quarter
                    for k in list(self._store.keys())[: self._max_keys // 4]:
                        del self._store[k]

            entry = self._store.get(key)
            if not entry or entry[1] <= now:
                expires_at = now + window_seconds
                count = 1
            else:
                count = entry[0] + 1
                expires_at = entry[1]
            self._store[key] = (count, expires_at)

        ttl_sec = max(1, int(math.ceil(expires_at - now)))
        allowed = count <= limit
        remaining = max(0, limit - count)
        return RateLimitResult(
            allowed=allowed,
            limit=limit,
            remaining=remaining,
            reset_epoch=int(expires_at),
            retry_after=ttl_sec if not allowed else 0,
            current_count=count,
            degraded=True,
        )


_local_fallback = _LocalFallbackLimiter()
_redis_override: Optional[Any] = None


def set_redis_client_for_testing(client: Optional[Any]) -> None:
    """Allow automated tests to inject a shared Redis-compatible client."""
    global _redis_override
    _redis_override = client


def _get_failure_mode(tier: str) -> str:
    if tier == "auth":
        mode = settings.RATE_LIMIT_REDIS_FAILURE_MODE_AUTH
    elif tier == "ai":
        mode = settings.RATE_LIMIT_REDIS_FAILURE_MODE_AI
    else:
        mode = settings.RATE_LIMIT_REDIS_FAILURE_MODE_API

    # Never silently disable auth/AI rate limiting in production
    if settings.APP_ENV == "production" and tier in ("auth", "ai") and mode == "fail_open":
        return "local_fallback"
    return mode


async def check_rate_limit(
    policy_name: str,
    subject_key: str,
    limit_spec: str,
    tier: str = "api",
) -> RateLimitResult:
    limit, window_seconds = parse_rate_limit(limit_spec)
    now = time.time()

    if not settings.RATE_LIMIT_ENABLED:
        return RateLimitResult(
            allowed=True,
            limit=limit,
            remaining=limit,
            reset_epoch=int(now + window_seconds),
            retry_after=0,
            current_count=0,
        )

    redis_key = f"nexmeet:rl:{policy_name}:{subject_key}"
    window_ms = window_seconds * 1000

    try:
        r = _redis_override if _redis_override is not None else await get_redis()
        res = await r.eval(_RATE_LIMIT_LUA, 1, redis_key, window_ms)
        count = int(res[0])
        ttl_ms = max(1000, int(res[1]))
        ttl_sec = max(1, int(math.ceil(ttl_ms / 1000.0)))
        allowed = count <= limit
        remaining = max(0, limit - count)
        return RateLimitResult(
            allowed=allowed,
            limit=limit,
            remaining=remaining,
            reset_epoch=int(now + ttl_sec),
            retry_after=ttl_sec if not allowed else 0,
            current_count=count,
            degraded=False,
        )
    except Exception as exc:
        # Log failure without exposing REDIS_URL or credentials
        logger.error(f"Rate limiter Redis error ({type(exc).__name__}) for tier={tier} policy={policy_name}")
        mode = _get_failure_mode(tier)
        if mode == "fail_closed":
            raise HTTPException(
                status_code=503,
                detail="Service temporarily unavailable while rate limiting protection is recovering.",
            )
        if mode == "fail_open":
            return RateLimitResult(
                allowed=True,
                limit=limit,
                remaining=limit,
                reset_epoch=int(now + window_seconds),
                retry_after=0,
                current_count=0,
                degraded=True,
            )
        # Default: bounded local emergency fallback
        return await _local_fallback.hit(redis_key, limit, window_seconds)


def build_rate_limit_headers(result: RateLimitResult) -> Dict[str, str]:
    headers = {
        "X-RateLimit-Limit": str(result.limit),
        "X-RateLimit-Remaining": str(result.remaining),
        "X-RateLimit-Reset": str(result.reset_epoch),
    }
    if not result.allowed:
        headers["Retry-After"] = str(max(1, result.retry_after))
    if result.degraded:
        headers["X-RateLimit-Mode"] = "degraded"
    return headers


def rate_limit_429_response(result: RateLimitResult) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={
            "detail": "Rate limit exceeded. Please try again later.",
            "error_code": "RATE_LIMIT_EXCEEDED",
            "retry_after": max(1, result.retry_after),
        },
        headers=build_rate_limit_headers(result),
    )


async def record_rate_limit_violation(
    endpoint: str,
    policy: str,
    ip: str,
    user_id: Optional[str] = None,
    violation_count: int = 1,
) -> None:
    masked = mask_ip(ip)
    ip_h = hash_ip(ip)
    logger.warning(
        f"Rate limit exceeded | policy={policy} endpoint={endpoint} "
        f"user_id={user_id or 'anon'} ip={masked} count={violation_count}"
    )
    try:
        from app.database import AsyncSessionLocal
        from app.models import AuditEvent

        actor_uuid = None
        if user_id:
            try:
                actor_uuid = uuid.UUID(str(user_id))
            except ValueError:
                actor_uuid = None

        async with AsyncSessionLocal() as db:
            db.add(
                AuditEvent(
                    actor_id=actor_uuid,
                    event_type="rate_limit_exceeded",
                    metadata={
                        "endpoint": endpoint,
                        "policy": policy,
                        "ip_masked": masked,
                        "ip_hash": ip_h,
                        "violation_count": violation_count,
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    },
                )
            )
            await db.commit()
    except Exception as exc:
        logger.error(f"Failed to persist rate limit audit event: {type(exc).__name__}")


def rate_limit_dependency(policy_name: str, limit_attr: str, tier: str = "api", key_by: str = "user_or_ip"):
    """
    FastAPI dependency factory for route-level rate limiting.
    key_by: 'ip' | 'user' | 'user_or_ip' | 'ip_and_user'
    """
    async def _dependency(request: Request) -> RateLimitResult:
        limit_spec = getattr(settings, limit_attr, "100/60")
        ip = get_client_ip(request)
        user_id = getattr(request.state, "rate_limit_user_id", None)

        if not user_id:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                try:
                    from app.utils.security import decode_token
                    payload = decode_token(auth_header.removeprefix("Bearer ").strip())
                    if payload.get("sub"):
                        user_id = str(payload["sub"])
                        request.state.rate_limit_user_id = user_id
                except Exception:
                    user_id = None

        if key_by == "ip":
            subject = f"ip:{ip}"
        elif key_by == "user":
            subject = f"user:{user_id}" if user_id else f"ip:{ip}"
        elif key_by == "ip_and_user" and user_id:
            # Enforce both IP and user limits independently
            res_ip = await check_rate_limit(f"{policy_name}:ip", f"ip:{ip}", limit_spec, tier=tier)
            if not res_ip.allowed:
                await record_rate_limit_violation(request.url.path, f"{policy_name}:ip", ip, user_id, res_ip.current_count)
                raise HTTPException(
                    status_code=429,
                    detail="Rate limit exceeded. Please try again later.",
                    headers=build_rate_limit_headers(res_ip),
                )
            subject = f"user:{user_id}"
        else:
            subject = f"user:{user_id}" if user_id else f"ip:{ip}"

        result = await check_rate_limit(policy_name, subject, limit_spec, tier=tier)
        request.state.rate_limit_result = result
        if not result.allowed:
            await record_rate_limit_violation(request.url.path, policy_name, ip, user_id, result.current_count)
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Please try again later.",
                headers=build_rate_limit_headers(result),
            )
        return result

    return _dependency


async def get_rate_limiter_health() -> Dict[str, Any]:
    redis_ok = False
    latency_ms: Optional[int] = None
    t0 = time.monotonic()
    try:
        r = _redis_override if _redis_override is not None else await get_redis()
        pong = await asyncio.wait_for(r.ping(), timeout=1.5)
        redis_ok = bool(pong)
        latency_ms = int((time.monotonic() - t0) * 1000)
    except Exception:
        redis_ok = False

    return {
        "enabled": settings.RATE_LIMIT_ENABLED,
        "backend": "redis" if redis_ok else "degraded_fallback",
        "redis_connected": redis_ok,
        "redis_latency_ms": latency_ms,
        "failure_policies": {
            "auth": _get_failure_mode("auth"),
            "ai": _get_failure_mode("ai"),
            "api": _get_failure_mode("api"),
        },
    }
