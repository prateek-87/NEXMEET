"""
MCP Management REST APIs (/api/mcp/*):
- Server status & capabilities
- Scoped MCP API token lifecycle (create, list prefix, revoke)
- External MCP server connections (Google Calendar, Slack, Notion, GitHub, CRM, custom)
- Explicit write-action approval queue (approve / reject)
- Meeting Intelligence workflows (pre-meeting, post-meeting, cross-meeting search)
- Audit logs
"""
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.mcp_client.manager import EXTERNAL_PROVIDER_CATALOG, call_external_tool, connect_and_discover
from app.mcp_client.workflows import (
    workflow_post_meeting_prepare_tasks,
    workflow_pre_meeting_brief,
    workflow_search_across_meetings,
)
from app.mcp_server.security import encrypt_credentials, generate_mcp_token, record_mcp_audit
from app.models import ActionItem, AuditEvent, MCPApiToken, MCPApprovalRequest, MCPExternalServer, User
from app.services.rate_limiter import rate_limit_dependency
from app.utils.security import require_developer_or_admin

mcp_router = APIRouter(
    prefix="/api/mcp",
    tags=["mcp"],
    dependencies=[Depends(rate_limit_dependency("mcp_api", "RATE_LIMIT_MCP", tier="api", key_by="user"))],
)


# ---- Pydantic Schemas ----
class MCPTokenCreate(BaseModel):
    name: str
    allow_write: bool = False
    expires_days: int = 30


class ExternalServerCreate(BaseModel):
    name: str
    provider: str
    endpoint_url: str
    auth_type: str = "bearer"
    credentials: Dict[str, Any] = {}
    permission_mode: str = "read_only"


class ExternalServerPermissionUpdate(BaseModel):
    permission_mode: str  # read_only | approval_required


class WorkflowSearchRequest(BaseModel):
    query: str


class WorkflowPreMeetingRequest(BaseModel):
    topic: str


# ---- 1. Status & Capabilities ----
@mcp_router.get("/status")
async def get_mcp_status(current_user: User = Depends(require_developer_or_admin)):
    return {
        "server_name": "NAXMEET MCP Server",
        "protocol": "Model Context Protocol (MCP)",
        "transports": {
            "streamable_http": "/mcp",
            "stdio": "python -m app.mcp_server.stdio_runner",
        },
        "resources": [
            "nexmeet://meetings",
            "nexmeet://meetings/{meeting_id}/transcript",
            "nexmeet://meetings/{meeting_id}/summary",
            "nexmeet://meetings/{meeting_id}/action-items",
            "nexmeet://meetings/{meeting_id}/decisions",
        ],
        "tools": [
            {"name": "search_meetings", "access": "read"},
            {"name": "get_meeting_details", "access": "read"},
            {"name": "get_meeting_transcript", "access": "read"},
            {"name": "get_meeting_summary", "access": "read"},
            {"name": "get_action_items", "access": "read"},
            {"name": "search_meeting_context", "access": "read"},
            {"name": "get_live_meeting_context", "access": "read"},
            {"name": "create_followup_task", "access": "write_approval_required"},
            {"name": "schedule_followup_meeting", "access": "write_approval_required"},
        ],
        "prompts": ["pre_meeting_brief", "post_meeting_followup"],
        "security": {
            "auth": "Bearer MCP Token (nmx_...) or JWT",
            "default_access": "read_only",
            "consent_enforced": True,
            "rate_limit": "60 requests / minute per user",
        },
        "provider_catalog": EXTERNAL_PROVIDER_CATALOG,
    }


# ---- 2. Scoped MCP Tokens ----
@mcp_router.get("/tokens")
async def list_mcp_tokens(
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MCPApiToken)
        .where(MCPApiToken.user_id == current_user.id)
        .order_by(desc(MCPApiToken.created_at))
    )
    tokens = res.scalars().all()
    return [
        {
            "id": str(t.id),
            "name": t.name,
            "token_prefix": t.token_prefix,
            "scopes": t.scopes,
            "allow_write": t.allow_write,
            "is_revoked": t.is_revoked,
            "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None,
            "expires_at": t.expires_at.isoformat() if t.expires_at else None,
            "created_at": t.created_at.isoformat(),
        }
        for t in tokens
    ]


@mcp_router.post("/tokens", status_code=201)
async def create_mcp_token(
    data: MCPTokenCreate,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    raw, prefix, tok_hash = generate_mcp_token()
    scopes = ["mcp:read", "mcp:write"] if data.allow_write else ["mcp:read"]
    tok = MCPApiToken(
        user_id=current_user.id,
        workspace_id=current_user.workspace_id,
        name=data.name.strip(),
        token_prefix=prefix,
        token_hash=tok_hash,
        scopes=scopes,
        allow_write=data.allow_write,
        expires_at=datetime.utcnow() + timedelta(days=max(1, min(data.expires_days, 365))),
    )
    db.add(tok)
    await db.commit()
    await db.refresh(tok)
    await record_mcp_audit(
        db, current_user.id, "mcp_token_created",
        metadata={"token_id": str(tok.id), "allow_write": tok.allow_write},
    )
    return {
        "id": str(tok.id),
        "name": tok.name,
        "raw_token": raw,  # Shown once; never stored in plaintext
        "token_prefix": tok.token_prefix,
        "allow_write": tok.allow_write,
        "scopes": tok.scopes,
        "expires_at": tok.expires_at.isoformat(),
    }


@mcp_router.delete("/tokens/{token_id}")
async def revoke_mcp_token(
    token_id: uuid.UUID,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MCPApiToken).where(MCPApiToken.id == token_id, MCPApiToken.user_id == current_user.id)
    )
    tok = res.scalar_one_or_none()
    if not tok:
        raise HTTPException(status_code=404, detail="MCP token not found")
    tok.is_revoked = True
    await db.commit()
    await record_mcp_audit(db, current_user.id, "mcp_token_revoked", metadata={"token_id": str(tok.id)})
    return {"status": "revoked", "id": str(tok.id)}


# ---- 3. External MCP Servers ----
@mcp_router.get("/servers")
async def list_external_servers(
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MCPExternalServer)
        .where(MCPExternalServer.user_id == current_user.id)
        .order_by(desc(MCPExternalServer.created_at))
    )
    servers = res.scalars().all()
    return [
        {
            "id": str(s.id),
            "name": s.name,
            "provider": s.provider,
            "transport": s.transport,
            "endpoint_url": s.endpoint_url,
            "auth_type": s.auth_type,
            "permission_mode": s.permission_mode,
            "status": s.status,
            "last_connected_at": s.last_connected_at.isoformat() if s.last_connected_at else None,
            "last_error": s.last_error,
            "discovered_tools": s.discovered_tools or [],
            "discovered_resources": s.discovered_resources or [],
            "has_credentials": bool(s.encrypted_credentials),
            "created_at": s.created_at.isoformat(),
        }
        for s in servers
    ]


@mcp_router.post("/servers", status_code=201)
async def add_external_server(
    data: ExternalServerCreate,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    if data.permission_mode not in ("read_only", "approval_required"):
        raise HTTPException(status_code=422, detail="permission_mode must be read_only or approval_required")

    enc = encrypt_credentials(data.credentials) if data.credentials else None
    srv = MCPExternalServer(
        user_id=current_user.id,
        workspace_id=current_user.workspace_id,
        name=data.name.strip(),
        provider=data.provider,
        endpoint_url=data.endpoint_url.strip(),
        auth_type=data.auth_type,
        encrypted_credentials=enc,
        permission_mode=data.permission_mode,
        status="disconnected",
    )
    db.add(srv)
    await db.commit()
    await db.refresh(srv)
    await record_mcp_audit(
        db, current_user.id, "mcp_external_added",
        metadata={"server_id": str(srv.id), "provider": srv.provider},
    )
    return {"id": str(srv.id), "name": srv.name, "provider": srv.provider, "status": srv.status}


@mcp_router.post(
    "/servers/{server_id}/connect",
    dependencies=[Depends(rate_limit_dependency("mcp_sensitive", "RATE_LIMIT_MCP_SENSITIVE", tier="api", key_by="user"))],
)
async def connect_external_server(
    server_id: uuid.UUID,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MCPExternalServer).where(MCPExternalServer.id == server_id, MCPExternalServer.user_id == current_user.id)
    )
    srv = res.scalar_one_or_none()
    if not srv:
        raise HTTPException(status_code=404, detail="External MCP server not found")
    updated = await connect_and_discover(srv, db)
    return {
        "id": str(updated.id),
        "status": updated.status,
        "last_connected_at": updated.last_connected_at.isoformat() if updated.last_connected_at else None,
        "last_error": updated.last_error,
        "discovered_tools": updated.discovered_tools or [],
        "discovered_resources": updated.discovered_resources or [],
    }


@mcp_router.patch("/servers/{server_id}/permissions")
async def update_server_permissions(
    server_id: uuid.UUID,
    data: ExternalServerPermissionUpdate,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    if data.permission_mode not in ("read_only", "approval_required"):
        raise HTTPException(status_code=422, detail="Invalid permission_mode")
    res = await db.execute(
        select(MCPExternalServer).where(MCPExternalServer.id == server_id, MCPExternalServer.user_id == current_user.id)
    )
    srv = res.scalar_one_or_none()
    if not srv:
        raise HTTPException(status_code=404, detail="External MCP server not found")
    srv.permission_mode = data.permission_mode
    await db.commit()
    return {"id": str(srv.id), "permission_mode": srv.permission_mode}


@mcp_router.delete("/servers/{server_id}")
async def disconnect_and_delete_server(
    server_id: uuid.UUID,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MCPExternalServer).where(MCPExternalServer.id == server_id, MCPExternalServer.user_id == current_user.id)
    )
    srv = res.scalar_one_or_none()
    if not srv:
        raise HTTPException(status_code=404, detail="External MCP server not found")
    await db.delete(srv)
    await db.commit()
    await record_mcp_audit(db, current_user.id, "mcp_external_removed", metadata={"server_id": str(server_id)})
    return {"status": "disconnected_and_removed", "id": str(server_id)}


# ---- 4. Write-Action Approval Queue ----
@mcp_router.get("/approvals")
async def list_approvals(
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MCPApprovalRequest)
        .where(MCPApprovalRequest.user_id == current_user.id)
        .order_by(desc(MCPApprovalRequest.created_at))
        .limit(50)
    )
    rows = res.scalars().all()
    return [
        {
            "id": str(r.id),
            "meeting_id": str(r.meeting_id) if r.meeting_id else None,
            "server_id": str(r.server_id) if r.server_id else None,
            "tool_name": r.tool_name,
            "arguments": r.arguments,
            "status": r.status,
            "result": r.result,
            "created_at": r.created_at.isoformat(),
            "resolved_at": r.resolved_at.isoformat() if r.resolved_at else None,
        }
        for r in rows
    ]


@mcp_router.post(
    "/approvals/{approval_id}/approve",
    dependencies=[Depends(rate_limit_dependency("mcp_sensitive", "RATE_LIMIT_MCP_SENSITIVE", tier="api", key_by="user"))],
)
async def approve_write_action(
    approval_id: uuid.UUID,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MCPApprovalRequest).where(
            MCPApprovalRequest.id == approval_id,
            MCPApprovalRequest.user_id == current_user.id,
        )
    )
    req = res.scalar_one_or_none()
    if not req:
        raise HTTPException(status_code=404, detail="Approval request not found")
    if req.status != "pending":
        raise HTTPException(status_code=400, detail=f"Request already {req.status}")

    args = req.arguments or {}
    if req.tool_name == "create_followup_task" and req.meeting_id:
        ai = ActionItem(
            meeting_id=req.meeting_id,
            title=args.get("title", "Follow-up task"),
            owner=args.get("owner"),
            due_date=args.get("due_date"),
            status="open",
        )
        db.add(ai)
        await db.flush()
        req.status = "executed"
        req.result = {"action_item_id": str(ai.id)}
    elif req.server_id:
        srv_res = await db.execute(
            select(MCPExternalServer).where(
                MCPExternalServer.id == req.server_id,
                MCPExternalServer.user_id == current_user.id,
            )
        )
        srv = srv_res.scalar_one_or_none()
        if not srv or srv.status != "connected":
            req.status = "failed"
            req.result = {"error": "External MCP server is not connected"}
        elif srv.permission_mode == "read_only":
            req.status = "failed"
            req.result = {"error": "External MCP server is set to read_only"}
        else:
            try:
                ext_res = await call_external_tool(srv, req.tool_name, args)
                req.status = "executed"
                req.result = ext_res
            except Exception as exc:
                req.status = "failed"
                req.result = {"error": str(exc)}
    else:
        req.status = "approved"
        req.result = {"note": "Approved; connect an external Calendar MCP server to dispatch externally."}

    req.resolved_at = datetime.utcnow()
    await db.commit()
    await record_mcp_audit(
        db, current_user.id, "mcp_write_approved", meeting_id=req.meeting_id,
        metadata={"approval_id": str(req.id), "status": req.status},
    )
    return {"id": str(req.id), "status": req.status, "result": req.result}


@mcp_router.post("/approvals/{approval_id}/reject")
async def reject_write_action(
    approval_id: uuid.UUID,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MCPApprovalRequest).where(
            MCPApprovalRequest.id == approval_id,
            MCPApprovalRequest.user_id == current_user.id,
        )
    )
    req = res.scalar_one_or_none()
    if not req:
        raise HTTPException(status_code=404, detail="Approval request not found")
    req.status = "rejected"
    req.resolved_at = datetime.utcnow()
    await db.commit()
    await record_mcp_audit(
        db, current_user.id, "mcp_write_rejected", meeting_id=req.meeting_id,
        metadata={"approval_id": str(req.id)},
    )
    return {"id": str(req.id), "status": req.status}


# ---- 5. Meeting Intelligence Workflows ----
@mcp_router.post(
    "/workflows/search",
    dependencies=[Depends(rate_limit_dependency("mcp_sensitive", "RATE_LIMIT_MCP_SENSITIVE", tier="api", key_by="user"))],
)
async def run_search_workflow(
    data: WorkflowSearchRequest,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    return await workflow_search_across_meetings(data.query, current_user.id, db)


@mcp_router.post(
    "/workflows/pre-meeting",
    dependencies=[Depends(rate_limit_dependency("mcp_sensitive", "RATE_LIMIT_MCP_SENSITIVE", tier="api", key_by="user"))],
)
async def run_pre_meeting_workflow(
    data: WorkflowPreMeetingRequest,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    return await workflow_pre_meeting_brief(data.topic, current_user.id, db)


@mcp_router.post(
    "/workflows/post-meeting/{meeting_id}",
    dependencies=[Depends(rate_limit_dependency("mcp_sensitive", "RATE_LIMIT_MCP_SENSITIVE", tier="api", key_by="user"))],
)
async def run_post_meeting_workflow(
    meeting_id: uuid.UUID,
    target_server_id: Optional[uuid.UUID] = None,
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    return await workflow_post_meeting_prepare_tasks(meeting_id, current_user.id, db, target_server_id)


# ---- 6. Audit Log ----
@mcp_router.get("/audit")
async def get_mcp_audit(
    current_user: User = Depends(require_developer_or_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(AuditEvent)
        .where(AuditEvent.actor_id == current_user.id, AuditEvent.event_type.like("mcp_%"))
        .order_by(desc(AuditEvent.created_at))
        .limit(50)
    )
    events = res.scalars().all()
    return [
        {
            "id": str(e.id),
            "event_type": e.event_type,
            "meeting_id": str(e.meeting_id) if e.meeting_id else None,
            "metadata": e.metadata,
            "created_at": e.created_at.isoformat(),
        }
        for e in events
    ]
