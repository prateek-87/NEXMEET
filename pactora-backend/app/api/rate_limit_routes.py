"""
Admin Rate-Limit Monitoring & Health APIs (/api/admin/rate-limits/*).
Restricted strictly to authenticated administrators.
"""
from collections import Counter
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import AuditEvent, User
from app.services.rate_limiter import get_rate_limiter_health
from app.utils.security import require_admin

admin_rate_limit_router = APIRouter(prefix="/api/admin/rate-limits", tags=["admin-rate-limits"])


@admin_rate_limit_router.get("/violations")
async def list_rate_limit_violations(
    limit: int = Query(default=50, ge=1, le=200),
    policy: Optional[str] = None,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(AuditEvent)
        .where(AuditEvent.event_type == "rate_limit_exceeded")
        .order_by(desc(AuditEvent.created_at))
        .limit(limit)
    )
    res = await db.execute(stmt)
    events = list(res.scalars().all())

    items = []
    by_policy: Counter = Counter()
    by_endpoint: Counter = Counter()

    for ev in events:
        meta = ev.metadata or {}
        ev_policy = meta.get("policy", "unknown")
        if policy and ev_policy != policy:
            continue
        endpoint = meta.get("endpoint", "unknown")
        by_policy[ev_policy] += 1
        by_endpoint[endpoint] += 1
        items.append({
            "id": str(ev.id),
            "user_id": str(ev.actor_id) if ev.actor_id else None,
            "endpoint": endpoint,
            "policy": ev_policy,
            "ip_masked": meta.get("ip_masked", "unknown"),
            "ip_hash": meta.get("ip_hash"),
            "violation_count": meta.get("violation_count", 1),
            "timestamp": meta.get("timestamp") or ev.created_at.isoformat(),
        })

    return {
        "total": len(items),
        "summary_by_policy": dict(by_policy),
        "summary_by_endpoint": dict(by_endpoint),
        "violations": items,
    }


@admin_rate_limit_router.get("/health")
async def rate_limit_health(current_user: User = Depends(require_admin)):
    health = await get_rate_limiter_health()
    return {
        **health,
        "policies": {
            "login": settings.RATE_LIMIT_LOGIN,
            "register": settings.RATE_LIMIT_REGISTER,
            "password_reset": settings.RATE_LIMIT_PASSWORD_RESET,
            "refresh": settings.RATE_LIMIT_REFRESH,
            "api_default": settings.RATE_LIMIT_API_DEFAULT,
            "ai_copilot": settings.RATE_LIMIT_AI_COPILOT,
            "ai_summary_mom": settings.RATE_LIMIT_AI_SUMMARY_MOM,
            "mcp": settings.RATE_LIMIT_MCP,
            "mcp_sensitive": settings.RATE_LIMIT_MCP_SENSITIVE,
            "recording_download": settings.RATE_LIMIT_RECORDING_DOWNLOAD,
            "ws_connect": settings.RATE_LIMIT_WS_CONNECT,
            "ws_message": settings.RATE_LIMIT_WS_MESSAGE,
        },
    }
