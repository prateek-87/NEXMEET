"""
NAXMEET Backend — FastAPI Main Application
"""
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.database import AsyncSessionLocal, create_tables
from app.api import (
    auth_router, user_router, meeting_router, transcript_router,
    chat_router, mom_router, action_router, catchup_router
)
from app.api.mcp_routes import mcp_router
from app.api.recording_routes import recording_router
from app.api.rate_limit_routes import admin_rate_limit_router
from app.api.ip_whitelist_routes import admin_ip_whitelist_router
from app.api.moderation_routes import moderation_router
from app.services.ip_whitelist_service import check_http_ip_access
from app.mcp_server.context import current_mcp_token, current_mcp_user
from app.mcp_server.security import authenticate_mcp_bearer
from app.mcp_server.server import mcp as nexmeet_mcp
from app.websocket.handlers import meeting_ws_handler
from app.utils.logger import get_logger
from app.utils.redis_client import close_redis
from app.utils.security import decode_token
from app.services.rate_limiter import (
    build_rate_limit_headers,
    check_rate_limit,
    get_client_ip,
    get_rate_limiter_health,
    rate_limit_429_response,
    record_rate_limit_violation,
)

logger = get_logger(__name__)

mcp_http_app = nexmeet_mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("NAXMEET backend starting up...")
    await create_tables()
    logger.info("Database tables verified.")
    async with nexmeet_mcp.session_manager.run():
        yield
    logger.info("NAXMEET backend shutting down...")
    await close_redis()


app = FastAPI(
    title="NAXMEET API",
    description="Multilingual AI Meeting Companion — Backend API",
    version="2.1.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# REST Routers
app.include_router(auth_router)
app.include_router(user_router)
app.include_router(meeting_router)
app.include_router(transcript_router)
app.include_router(chat_router)
app.include_router(mom_router)
app.include_router(action_router)
app.include_router(catchup_router)
app.include_router(mcp_router)
app.include_router(recording_router)
app.include_router(admin_rate_limit_router)
app.include_router(admin_ip_whitelist_router)
app.include_router(moderation_router)


@app.middleware("http")
async def global_rate_limit_middleware(request: Request, call_next):
    path = request.url.path
    # Skip docs, health, Recall.ai webhooks (protected by signature+idempotency), and /mcp (handled by mcp_auth_middleware)
    if (
        path in ("/", "/health", "/docs", "/openapi.json", "/redoc")
        or path.startswith("/mcp")
        or path.endswith("/webhooks/recall")
        or request.method == "OPTIONS"
    ):
        return await call_next(request)

    ip = get_client_ip(request)
    user_id = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        try:
            payload = decode_token(auth_header.removeprefix("Bearer ").strip())
            if payload.get("sub"):
                user_id = str(payload["sub"])
                request.state.rate_limit_user_id = user_id
        except Exception:
            user_id = None

    subject = f"user:{user_id}" if user_id else f"ip:{ip}"
    try:
        result = await check_rate_limit("api_default", subject, settings.RATE_LIMIT_API_DEFAULT, tier="api")
    except Exception as exc:
        status_code = getattr(exc, "status_code", 503)
        detail = getattr(exc, "detail", "Service temporarily unavailable")
        return JSONResponse(status_code=status_code, content={"detail": detail})

    if not result.allowed:
        await record_rate_limit_violation(path, "api_default", ip, user_id, result.current_count)
        return rate_limit_429_response(result)

    response = await call_next(request)
    active_result = getattr(request.state, "rate_limit_result", None) or result
    for k, v in build_rate_limit_headers(active_result).items():
        response.headers[k] = v
    return response


@app.middleware("http")
async def mcp_auth_middleware(request: Request, call_next):
    if request.url.path.startswith("/mcp"):
        auth_header = request.headers.get("Authorization", "")
        token = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""
        try:
            async with AsyncSessionLocal() as db:
                user, mcp_tok = await authenticate_mcp_bearer(token, db)
                if user.role not in ("admin", "developer"):
                    return JSONResponse(status_code=403, content={"detail": "Developer or Administrator privileges required"})
        except Exception as exc:
            status_code = getattr(exc, "status_code", 401)
            detail = getattr(exc, "detail", "Unauthorized MCP request")
            return JSONResponse(status_code=status_code, content={"detail": detail})

        ip = get_client_ip(request)
        # Enforce per-token AND per-user limits independently for MCP Streamable HTTP
        tok_res = await check_rate_limit("mcp_token", f"tok:{mcp_tok.id}", settings.RATE_LIMIT_MCP, tier="api")
        if not tok_res.allowed:
            await record_rate_limit_violation(request.url.path, "mcp_token", ip, str(user.id), tok_res.current_count)
            return rate_limit_429_response(tok_res)

        usr_res = await check_rate_limit("mcp_user", f"user:{user.id}", settings.RATE_LIMIT_MCP, tier="api")
        if not usr_res.allowed:
            await record_rate_limit_violation(request.url.path, "mcp_user", ip, str(user.id), usr_res.current_count)
            return rate_limit_429_response(usr_res)

        u_tok = current_mcp_user.set(user)
        t_tok = current_mcp_token.set(mcp_tok)
        try:
            response = await call_next(request)
            for k, v in build_rate_limit_headers(tok_res).items():
                response.headers[k] = v
            return response
        finally:
            current_mcp_user.reset(u_tok)
            current_mcp_token.reset(t_tok)
    return await call_next(request)


@app.middleware("http")
async def ip_whitelist_middleware(request: Request, call_next):
    async with AsyncSessionLocal() as db:
        allowed, _mode, _ip = await check_http_ip_access(request, db)
    if not allowed:
        return JSONResponse(
            status_code=403,
            content={
                "detail": "Access denied: IP address is not whitelisted",
                "error_code": "IP_NOT_WHITELISTED",
            },
        )
    return await call_next(request)


# WebSocket endpoint
@app.websocket("/ws/meetings/{meeting_id}")
async def websocket_meeting(websocket: WebSocket, meeting_id: str):
    await meeting_ws_handler(websocket, meeting_id)


@app.get("/")
async def root():
    return {"status": "ok", "service": "NAXMEET API", "version": "2.1.0", "health": "/health", "docs": "/docs"}


@app.get("/health")
async def health():
    rl_health = await get_rate_limiter_health()
    return {
        "status": "ok",
        "service": "NAXMEET API",
        "version": "2.1.0",
        "redis": {"connected": rl_health["redis_connected"], "latency_ms": rl_health["redis_latency_ms"]},
        "rate_limiter": rl_health,
    }


# Mount NAXMEET MCP Server (Streamable HTTP at /mcp)
app.mount("/", mcp_http_app)
