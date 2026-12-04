"""
Request-scoped MCP context (authenticated user & token permissions).
"""
from contextvars import ContextVar
from typing import Optional
from app.models import MCPApiToken, User

current_mcp_user: ContextVar[Optional[User]] = ContextVar("current_mcp_user", default=None)
current_mcp_token: ContextVar[Optional[MCPApiToken]] = ContextVar("current_mcp_token", default=None)


def require_mcp_user() -> User:
    user = current_mcp_user.get()
    if user is None:
        raise PermissionError("Unauthenticated MCP request")
    return user


def require_write_permission() -> None:
    tok = current_mcp_token.get()
    if tok is not None and not tok.allow_write:
        raise PermissionError("Read-only MCP token cannot invoke write tools")
