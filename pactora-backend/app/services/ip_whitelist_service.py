"""
IP Whitelisting & Server Access Control Service.

Supports:
- IPv4, IPv6, and CIDR ranges
- Three configurable protection modes: DISABLED, ADMIN_ONLY, FULL_SERVER
- Trusted-proxy-aware client IP extraction (never trusts arbitrary X-Forwarded-For)
- Emergency recovery via server-side IP_WHITELIST_EMERGENCY_IPS or IP_WHITELIST_BYPASS_TOKEN
- Audit logging of blocked access attempts and all whitelist mutations
"""
from datetime import datetime
import hmac
import ipaddress
import time
from typing import Dict, List, Optional, Tuple
import uuid

from fastapi import Request, WebSocket
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import AuditEvent, IPWhitelistConfig, IPWhitelistEntry
from app.services.rate_limiter import get_client_ip, get_ws_client_ip, hash_ip, mask_ip
from app.utils.logger import get_logger

logger = get_logger(__name__)

VALID_MODES = ("DISABLED", "ADMIN_ONLY", "FULL_SERVER")

# Short-lived in-process cache (invalidated immediately on any admin update)
_cache_mode: Optional[str] = None
_cache_entries: List[Tuple[uuid.UUID, str]] = []
_cache_ts: float = 0.0
_CACHE_TTL_SECONDS = 3.0


def invalidate_whitelist_cache() -> None:
    global _cache_mode, _cache_entries, _cache_ts
    _cache_mode = None
    _cache_entries = []
    _cache_ts = 0.0


def validate_ip_or_cidr(raw: str) -> str:
    """Validate IPv4, IPv6, or CIDR string and return canonical representation."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("IP address or CIDR range is required")
    net = ipaddress.ip_network(cleaned, strict=False)
    # Represent single host /32 (IPv4) or /128 (IPv6) as plain address; otherwise CIDR
    if (net.version == 4 and net.prefixlen == 32) or (net.version == 6 and net.prefixlen == 128):
        return str(net.network_address)
    return str(net)


def ip_matches_cidrs(client_ip: str, cidrs: List[str]) -> bool:
    if not client_ip or client_ip in ("unknown", "invalid"):
        return False
    try:
        addr = ipaddress.ip_address(client_ip.strip())
    except ValueError:
        return False

    for item in cidrs:
        try:
            net = ipaddress.ip_network(item.strip(), strict=False)
            if addr.version == net.version and addr in net:
                return True
        except ValueError:
            continue
    return False


async def get_or_create_whitelist_config(db: AsyncSession) -> IPWhitelistConfig:
    res = await db.execute(select(IPWhitelistConfig).where(IPWhitelistConfig.id == 1))
    cfg = res.scalar_one_or_none()
    if not cfg:
        default_mode = settings.IP_WHITELIST_DEFAULT_MODE.upper()
        if default_mode not in VALID_MODES:
            default_mode = "DISABLED"
        cfg = IPWhitelistConfig(id=1, mode=default_mode)
        db.add(cfg)
        await db.commit()
        await db.refresh(cfg)
    return cfg


async def _load_active_state(db: AsyncSession) -> Tuple[str, List[Tuple[uuid.UUID, str]]]:
    global _cache_mode, _cache_entries, _cache_ts
    now = time.monotonic()
    if _cache_mode is not None and (now - _cache_ts) < _CACHE_TTL_SECONDS:
        return _cache_mode, _cache_entries

    cfg = await get_or_create_whitelist_config(db)
    res = await db.execute(
        select(IPWhitelistEntry.id, IPWhitelistEntry.cidr_or_ip)
        .where(IPWhitelistEntry.is_enabled == True)
    )
    entries = [(row[0], row[1]) for row in res.all()]
    _cache_mode = cfg.mode
    _cache_entries = entries
    _cache_ts = now
    return cfg.mode, entries


def _is_public_exempt_path(path: str) -> bool:
    if path in ("/", "/health", "/docs", "/openapi.json", "/redoc"):
        return True
    # Recall.ai webhooks authenticate via cryptographic webhook signatures
    if path.endswith("/webhooks/recall"):
        return True
    if not settings.IP_WHITELIST_PROTECT_PUBLIC_AUTH and path in (
        "/api/auth/login",
        "/api/auth/register",
        "/api/auth/password-reset",
        "/api/auth/refresh",
    ):
        return True
    return False


def _is_admin_or_mcp_path(path: str) -> bool:
    return path.startswith("/api/admin") or path.startswith("/api/mcp") or path.startswith("/mcp")


async def check_ip_access(
    path: str,
    client_ip: str,
    headers: Dict[str, str],
    db: AsyncSession,
    method: str = "GET",
) -> Tuple[bool, str]:
    """
    Evaluate whether client_ip is allowed to access `path`.
    Returns (allowed, active_mode).
    """
    if method == "OPTIONS" or _is_public_exempt_path(path):
        return True, "EXEMPT"

    mode, entries = await _load_active_state(db)
    if mode == "DISABLED":
        return True, mode

    if mode == "ADMIN_ONLY" and not _is_admin_or_mcp_path(path):
        return True, mode

    # Emergency recovery via server-side IP_WHITELIST_EMERGENCY_IPS
    if settings.emergency_ips_list and ip_matches_cidrs(client_ip, settings.emergency_ips_list):
        return True, mode

    # Emergency recovery via server-side IP_WHITELIST_BYPASS_TOKEN header
    recovery_hdr = headers.get("x-nexmeet-recovery-token", "")
    if settings.IP_WHITELIST_BYPASS_TOKEN and recovery_hdr:
        if hmac.compare_digest(recovery_hdr, settings.IP_WHITELIST_BYPASS_TOKEN):
            db.add(AuditEvent(
                event_type="ip_whitelist_emergency_bypass",
                metadata={
                    "endpoint": path,
                    "mode": mode,
                    "ip_masked": mask_ip(client_ip),
                    "ip_hash": hash_ip(client_ip),
                    "timestamp": datetime.utcnow().isoformat(),
                },
            ))
            await db.commit()
            return True, mode

    # Check active whitelist entries
    matched_id: Optional[uuid.UUID] = None
    for entry_id, cidr in entries:
        if ip_matches_cidrs(client_ip, [cidr]):
            matched_id = entry_id
            break

    if matched_id is not None:
        # Update last_used_at
        res = await db.execute(select(IPWhitelistEntry).where(IPWhitelistEntry.id == matched_id))
        row = res.scalar_one_or_none()
        if row:
            row.last_used_at = datetime.utcnow()
            await db.commit()
        return True, mode

    # Blocked — record audit log without exposing internal security config
    logger.warning(f"IP whitelist blocked | mode={mode} endpoint={path} ip={mask_ip(client_ip)}")
    db.add(AuditEvent(
        event_type="ip_whitelist_blocked",
        metadata={
            "endpoint": path,
            "mode": mode,
            "ip_masked": mask_ip(client_ip),
            "ip_hash": hash_ip(client_ip),
            "timestamp": datetime.utcnow().isoformat(),
        },
    ))
    await db.commit()
    return False, mode


async def check_http_ip_access(request: Request, db: AsyncSession) -> Tuple[bool, str, str]:
    client_ip = get_client_ip(request)
    headers = {k.lower(): v for k, v in request.headers.items()}
    allowed, mode = await check_ip_access(request.url.path, client_ip, headers, db, request.method)
    return allowed, mode, client_ip


async def check_ws_ip_access(websocket: WebSocket, path: str, db: AsyncSession) -> Tuple[bool, str, str]:
    client_ip = get_ws_client_ip(websocket)
    headers = {k.lower(): v for k, v in websocket.headers.items()}
    allowed, mode = await check_ip_access(path, client_ip, headers, db, "GET")
    return allowed, mode, client_ip
