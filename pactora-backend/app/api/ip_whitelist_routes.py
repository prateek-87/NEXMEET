"""
Superadmin IP Whitelist & Server Access Control APIs (/api/admin/security/ip-whitelist/*).
Strictly restricted to authorized administrators (require_admin).
"""
from collections import Counter
from datetime import datetime
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import AuditEvent, IPWhitelistEntry, User
from app.services.ip_whitelist_service import (
    VALID_MODES,
    get_or_create_whitelist_config,
    invalidate_whitelist_cache,
    ip_matches_cidrs,
    validate_ip_or_cidr,
)
from app.services.rate_limiter import get_client_ip
from app.utils.security import require_admin

admin_ip_whitelist_router = APIRouter(
    prefix="/api/admin/security/ip-whitelist",
    tags=["admin-ip-whitelist"],
)


class ModeUpdateRequest(BaseModel):
    mode: str


class WhitelistEntryCreate(BaseModel):
    cidr_or_ip: str
    description: str = ""
    is_enabled: bool = True


class WhitelistEntryUpdate(BaseModel):
    description: Optional[str] = None
    is_enabled: Optional[bool] = None


def _serialize_entry(e: IPWhitelistEntry) -> dict:
    return {
        "id": str(e.id),
        "cidr_or_ip": e.cidr_or_ip,
        "description": e.description,
        "is_enabled": e.is_enabled,
        "created_by": str(e.created_by) if e.created_by else None,
        "created_at": e.created_at.isoformat() if e.created_at else None,
        "last_used_at": e.last_used_at.isoformat() if e.last_used_at else None,
    }


async def _ensure_admin_not_locked_out(
    client_ip: str,
    remaining_enabled_cidrs: list[str],
    target_mode: str,
) -> None:
    """Prevent removing/disabling the last authorized admin IP while enforcement is active."""
    if target_mode == "DISABLED":
        return
    if settings.emergency_ips_list and ip_matches_cidrs(client_ip, settings.emergency_ips_list):
        return
    if not remaining_enabled_cidrs:
        raise HTTPException(
            status_code=400,
            detail="Cannot leave zero active whitelist entries while IP whitelisting is enabled.",
        )
    if not ip_matches_cidrs(client_ip, remaining_enabled_cidrs):
        raise HTTPException(
            status_code=400,
            detail="Safety lock: this action would lock out your current admin IP address.",
        )


@admin_ip_whitelist_router.get("")
async def get_whitelist_status(
    request: Request,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    cfg = await get_or_create_whitelist_config(db)
    res = await db.execute(select(IPWhitelistEntry).order_by(desc(IPWhitelistEntry.created_at)))
    entries = list(res.scalars().all())
    return {
        "mode": cfg.mode,
        "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
        "current_client_ip": get_client_ip(request),
        "emergency_recovery_configured": bool(settings.emergency_ips_list or settings.IP_WHITELIST_BYPASS_TOKEN),
        "entries": [_serialize_entry(e) for e in entries],
    }


@admin_ip_whitelist_router.put("/mode")
async def update_whitelist_mode(
    data: ModeUpdateRequest,
    request: Request,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    new_mode = data.mode.strip().upper()
    if new_mode not in VALID_MODES:
        raise HTTPException(status_code=400, detail=f"Invalid mode. Must be one of: {', '.join(VALID_MODES)}")

    cfg = await get_or_create_whitelist_config(db)
    if new_mode != "DISABLED":
        res = await db.execute(select(IPWhitelistEntry.cidr_or_ip).where(IPWhitelistEntry.is_enabled == True))
        enabled_cidrs = [r[0] for r in res.all()]
        await _ensure_admin_not_locked_out(get_client_ip(request), enabled_cidrs, new_mode)

    old_mode = cfg.mode
    cfg.mode = new_mode
    cfg.updated_by = current_user.id
    cfg.updated_at = datetime.utcnow()
    db.add(AuditEvent(
        actor_id=current_user.id,
        event_type="ip_whitelist_mode_changed",
        metadata={"old_mode": old_mode, "new_mode": new_mode},
    ))
    await db.commit()
    await db.refresh(cfg)
    invalidate_whitelist_cache()
    return {"mode": cfg.mode, "updated_at": cfg.updated_at.isoformat()}


@admin_ip_whitelist_router.post("/entries", status_code=201)
async def add_whitelist_entry(
    data: WhitelistEntryCreate,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        canonical = validate_ip_or_cidr(data.cidr_or_ip)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid IPv4/IPv6 or CIDR notation: {exc}")

    existing = await db.execute(select(IPWhitelistEntry).where(IPWhitelistEntry.cidr_or_ip == canonical))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="This IP address or CIDR range is already whitelisted.")

    entry = IPWhitelistEntry(
        cidr_or_ip=canonical,
        description=data.description.strip(),
        is_enabled=data.is_enabled,
        created_by=current_user.id,
    )
    db.add(entry)
    db.add(AuditEvent(
        actor_id=current_user.id,
        event_type="ip_whitelist_added",
        metadata={"cidr_or_ip": canonical, "description": entry.description, "is_enabled": entry.is_enabled},
    ))
    await db.commit()
    await db.refresh(entry)
    invalidate_whitelist_cache()
    return _serialize_entry(entry)


@admin_ip_whitelist_router.patch("/entries/{entry_id}")
async def update_whitelist_entry(
    entry_id: uuid.UUID,
    data: WhitelistEntryUpdate,
    request: Request,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(IPWhitelistEntry).where(IPWhitelistEntry.id == entry_id))
    entry = res.scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Whitelist entry not found")

    if data.is_enabled is False and entry.is_enabled:
        cfg = await get_or_create_whitelist_config(db)
        other_res = await db.execute(
            select(IPWhitelistEntry.cidr_or_ip).where(
                IPWhitelistEntry.is_enabled == True,
                IPWhitelistEntry.id != entry.id,
            )
        )
        remaining = [r[0] for r in other_res.all()]
        await _ensure_admin_not_locked_out(get_client_ip(request), remaining, cfg.mode)

    if data.description is not None:
        entry.description = data.description.strip()
    if data.is_enabled is not None:
        entry.is_enabled = data.is_enabled

    db.add(AuditEvent(
        actor_id=current_user.id,
        event_type="ip_whitelist_updated",
        metadata={"entry_id": str(entry.id), "cidr_or_ip": entry.cidr_or_ip, "is_enabled": entry.is_enabled},
    ))
    await db.commit()
    await db.refresh(entry)
    invalidate_whitelist_cache()
    return _serialize_entry(entry)


@admin_ip_whitelist_router.delete("/entries/{entry_id}")
async def delete_whitelist_entry(
    entry_id: uuid.UUID,
    request: Request,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(IPWhitelistEntry).where(IPWhitelistEntry.id == entry_id))
    entry = res.scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Whitelist entry not found")

    cfg = await get_or_create_whitelist_config(db)
    if entry.is_enabled:
        other_res = await db.execute(
            select(IPWhitelistEntry.cidr_or_ip).where(
                IPWhitelistEntry.is_enabled == True,
                IPWhitelistEntry.id != entry.id,
            )
        )
        remaining = [r[0] for r in other_res.all()]
        await _ensure_admin_not_locked_out(get_client_ip(request), remaining, cfg.mode)

    cidr = entry.cidr_or_ip
    db.add(AuditEvent(
        actor_id=current_user.id,
        event_type="ip_whitelist_deleted",
        metadata={"entry_id": str(entry.id), "cidr_or_ip": cidr},
    ))
    await db.delete(entry)
    await db.commit()
    invalidate_whitelist_cache()
    return {"deleted": True, "id": str(entry_id)}


@admin_ip_whitelist_router.get("/blocked")
async def list_blocked_attempts(
    limit: int = 50,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(AuditEvent)
        .where(AuditEvent.event_type == "ip_whitelist_blocked")
        .order_by(desc(AuditEvent.created_at))
        .limit(min(200, max(1, limit)))
    )
    res = await db.execute(stmt)
    events = list(res.scalars().all())
    by_endpoint: Counter = Counter()
    items = []
    for ev in events:
        meta = ev.metadata or {}
        ep = meta.get("endpoint", "unknown")
        by_endpoint[ep] += 1
        items.append({
            "id": str(ev.id),
            "endpoint": ep,
            "mode": meta.get("mode", "unknown"),
            "ip_masked": meta.get("ip_masked", "unknown"),
            "ip_hash": meta.get("ip_hash"),
            "timestamp": meta.get("timestamp") or ev.created_at.isoformat(),
        })
    return {
        "total": len(items),
        "summary_by_endpoint": dict(by_endpoint),
        "blocked_attempts": items,
    }
