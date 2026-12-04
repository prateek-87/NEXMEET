"""
MCP Client Connection Manager — connects to authorized external MCP servers
(Google Calendar, Slack, Notion, GitHub, CRM, or custom Streamable HTTP MCP servers).
Never fakes connection states: real handshake via official MCP Python SDK.
"""
from datetime import datetime
from typing import Any, Dict, List, Optional
import uuid

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp_server.security import decrypt_credentials, record_mcp_audit
from app.models import MCPExternalServer
from app.utils.logger import get_logger

logger = get_logger(__name__)

EXTERNAL_PROVIDER_CATALOG: List[Dict[str, Any]] = [
    {
        "provider": "google_calendar",
        "name": "Google Calendar MCP",
        "description": "Read upcoming calendar events and schedule follow-up meetings (approval required).",
        "auth_type": "oauth",
        "required_fields": ["endpoint_url", "access_token"],
        "default_permission": "read_only",
    },
    {
        "provider": "slack",
        "name": "Slack MCP",
        "description": "Read channel context and post approved meeting summaries.",
        "auth_type": "bearer",
        "required_fields": ["endpoint_url", "bot_token"],
        "default_permission": "read_only",
    },
    {
        "provider": "notion",
        "name": "Notion MCP",
        "description": "Sync meeting notes, decisions, and action items to Notion databases.",
        "auth_type": "bearer",
        "required_fields": ["endpoint_url", "integration_token"],
        "default_permission": "read_only",
    },
    {
        "provider": "github",
        "name": "GitHub MCP",
        "description": "Create or reference issues from engineering meeting action items.",
        "auth_type": "bearer",
        "required_fields": ["endpoint_url", "pat_token"],
        "default_permission": "read_only",
    },
    {
        "provider": "crm",
        "name": "CRM MCP (HubSpot / Salesforce)",
        "description": "Retrieve account context before customer calls and log approved follow-ups.",
        "auth_type": "bearer",
        "required_fields": ["endpoint_url", "api_key"],
        "default_permission": "read_only",
    },
]


def _build_auth_headers(server: MCPExternalServer) -> Dict[str, str]:
    creds = decrypt_credentials(server.encrypted_credentials)
    token = (
        creds.get("access_token")
        or creds.get("bot_token")
        or creds.get("integration_token")
        or creds.get("pat_token")
        or creds.get("api_key")
        or creds.get("token")
    )
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


async def connect_and_discover(server: MCPExternalServer, db: AsyncSession) -> MCPExternalServer:
    """Perform a real MCP initialize + list_tools + list_resources handshake."""
    if not server.endpoint_url or not server.endpoint_url.startswith(("http://", "https://")):
        server.status = "error"
        server.last_error = "Invalid endpoint_url; Streamable HTTP requires http:// or https://"
        await db.commit()
        return server

    headers = _build_auth_headers(server)
    try:
        async with httpx.AsyncClient(headers=headers, timeout=10.0) as http_client:
            async with streamable_http_client(server.endpoint_url, http_client=http_client) as (
                read_stream,
                write_stream,
            ):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    tools_res = await session.list_tools()
                    resources_res = await session.list_resources()

                    server.discovered_tools = [
                        {"name": t.name, "description": t.description or ""}
                        for t in (tools_res.tools or [])
                    ]
                    server.discovered_resources = [
                        {"uri": str(r.uri), "name": r.name or str(r.uri)}
                        for r in (resources_res.resources or [])
                    ]
                    server.status = "connected"
                    server.last_connected_at = datetime.utcnow()
                    server.last_error = None
                    await db.commit()
                    await record_mcp_audit(
                        db, server.user_id, "mcp_external_connected",
                        metadata={"server_id": str(server.id), "provider": server.provider, "tools": len(server.discovered_tools)},
                    )
                    return server
    except Exception as exc:
        logger.warning(f"External MCP connection failed ({server.endpoint_url}): {exc}")
        server.status = "error"
        server.last_error = str(exc)[:500]
        await db.commit()
        await record_mcp_audit(
            db, server.user_id, "mcp_external_connect_failed",
            metadata={"server_id": str(server.id), "error": server.last_error},
        )
        return server


async def call_external_tool(
    server: MCPExternalServer,
    tool_name: str,
    arguments: Dict[str, Any],
) -> Dict[str, Any]:
    """Execute a tool on a connected external MCP server."""
    headers = _build_auth_headers(server)
    async with httpx.AsyncClient(headers=headers, timeout=15.0) as http_client:
        async with streamable_http_client(server.endpoint_url, http_client=http_client) as (
            read_stream,
            write_stream,
        ):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments)
                content = [getattr(c, "text", str(c)) for c in (result.content or [])]
                return {"is_error": bool(result.is_error), "content": content}
