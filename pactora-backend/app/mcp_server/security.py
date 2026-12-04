"""
MCP Security, Token Management, Credential Encryption, Rate Limiting, and Audit Logging.
"""
import base64
import hashlib
import json
import secrets
import time
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from cryptography.fernet import Fernet
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import AuditEvent, MCPApiToken, Meeting, User
from app.utils.security import decode_token

_rate_buckets: dict[str, list[float]] = defaultdict(list)
RATE_LIMIT_MAX = 60
RATE_LIMIT_WINDOW_SEC = 60


def _fernet() -> Fernet:
    key_bytes = hashlib.sha256(settings.SECRET_KEY.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(key_bytes))


def encrypt_credentials(data: Dict[str, Any]) -> str:
    return _fernet().encrypt(json.dumps(data).encode("utf-8")).decode("utf-8")


def decrypt_credentials(ciphertext: Optional[str]) -> Dict[str, Any]:
    if not ciphertext:
        return {}
    try:
        raw = _fernet().decrypt(ciphertext.encode("utf-8"))
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def hash_mcp_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_mcp_token() -> Tuple[str, str, str]:
    """Returns (raw_token, prefix, sha256_hash)."""
    raw = f"nmx_{secrets.token_urlsafe(32)}"
    return raw, raw[:10], hash_mcp_token(raw)


async def check_rate_limit(subject_key: str) -> None:
    """Sliding-window rate limiter (60 req/min per user)."""
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW_SEC
    bucket = [t for t in _rate_buckets[subject_key] if t > window_start]
    if len(bucket) >= RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="MCP rate limit exceeded. Try again shortly.",
        )
    bucket.append(now)
    _rate_buckets[subject_key] = bucket


async def authenticate_mcp_bearer(
    bearer_token: str,
    db: AsyncSession,
    require_write: bool = False,
) -> Tuple[User, Optional[MCPApiToken]]:
    """
    Authenticate an MCP request using either:
    1. Scoped MCP API token (`nmx_...`), OR
    2. Standard user JWT access token.
    """
    if not bearer_token:
        raise HTTPException(status_code=401, detail="Missing MCP authorization token")

    if bearer_token.startswith("nmx_"):
        token_hash = hash_mcp_token(bearer_token)
        res = await db.execute(select(MCPApiToken).where(MCPApiToken.token_hash == token_hash))
        tok = res.scalar_one_or_none()
        if not tok or tok.is_revoked:
            raise HTTPException(status_code=401, detail="Invalid or revoked MCP token")
        if tok.expires_at and tok.expires_at < datetime.utcnow():
            raise HTTPException(status_code=401, detail="MCP token expired")
        if require_write and not tok.allow_write:
            raise HTTPException(status_code=403, detail="MCP token is read-only; write scope required")

        user_res = await db.execute(select(User).where(User.id == tok.user_id))
        user = user_res.scalar_one_or_none()
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="User inactive")

        tok.last_used_at = datetime.utcnow()
        await db.commit()
        await check_rate_limit(str(user.id))
        return user, tok

    payload = decode_token(bearer_token)
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid JWT token")
    user_res = await db.execute(select(User).where(User.id == uuid.UUID(user_id)))
    user = user_res.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User inactive")
    await check_rate_limit(str(user.id))
    return user, None


async def verify_meeting_access(
    meeting_id: str,
    user_id: uuid.UUID,
    db: AsyncSession,
    require_consent: bool = False,
) -> Meeting:
    """Enforce tenant/user ownership and optional participant consent."""
    try:
        mid = uuid.UUID(meeting_id)
    except ValueError:
        raise ValueError("Invalid meeting_id UUID format")

    res = await db.execute(
        select(Meeting).where(Meeting.id == mid, Meeting.host_user_id == user_id)
    )
    meeting = res.scalar_one_or_none()
    if not meeting:
        raise PermissionError("Meeting not found or access denied")

    if require_consent and meeting.consent_status != "granted":
        raise PermissionError("Participant consent has not been granted for this meeting")

    return meeting


async def record_mcp_audit(
    db: AsyncSession,
    actor_id: uuid.UUID,
    event_type: str,
    meeting_id: Optional[uuid.UUID] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    audit = AuditEvent(
        actor_id=actor_id,
        meeting_id=meeting_id,
        event_type=event_type,
        metadata=metadata or {},
    )
    db.add(audit)
    await db.commit()
