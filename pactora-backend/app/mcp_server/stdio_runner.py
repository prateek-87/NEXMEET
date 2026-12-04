"""
STDIO entrypoint for local MCP clients (e.g. Claude Desktop, Cursor).
Usage:
  NAXMEET_USER_EMAIL=you@example.com python -m app.mcp_server.stdio_runner
"""
import asyncio
import os
import sys

from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.mcp_server.context import current_mcp_user
from app.mcp_server.server import mcp
from app.models import User


async def _bind_stdio_user() -> None:
    email = os.environ.get("NAXMEET_USER_EMAIL", "").strip()
    if not email:
        raise RuntimeError("NAXMEET_USER_EMAIL environment variable is required for STDIO MCP mode.")
    async with AsyncSessionLocal() as db:
        res = await db.execute(select(User).where(User.email == email))
        user = res.scalar_one_or_none()
        if not user:
            raise RuntimeError(f"User not found for NAXMEET_USER_EMAIL={email}")
        current_mcp_user.set(user)


if __name__ == "__main__":
    asyncio.run(_bind_stdio_user())
    mcp.run(transport="stdio")
