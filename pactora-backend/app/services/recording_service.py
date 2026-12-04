"""
Recording Service — manages real Recall.ai video recording lifecycle,
secure local/object-storage persistence, and HMAC-signed playback URLs.
"""
from datetime import datetime
import hashlib
import hmac
import os
import time
from typing import Any, Dict, List, Optional
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import AgentSession, AuditEvent, Meeting, MeetingRecording, TranscriptSegment
from app.services.provider_service import get_recall_bot_status
from app.utils.logger import get_logger

logger = get_logger(__name__)


def _ensure_storage_dir() -> str:
    base_dir = settings.RECORDINGS_STORAGE_DIR
    if os.environ.get("VERCEL"):
        import tempfile
        base_dir = os.path.join(tempfile.gettempdir(), "nexmeet_recordings")
    os.makedirs(base_dir, exist_ok=True)
    return base_dir


def create_signed_stream_token(recording_id: str, user_id: str, expires_seconds: int = 3600) -> str:
    exp = int(time.time()) + expires_seconds
    payload = f"{recording_id}:{user_id}:{exp}"
    sig = hmac.new(settings.SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{exp}.{user_id}.{sig}"


def verify_signed_stream_token(token: str, recording_id: str) -> Optional[str]:
    try:
        exp_str, user_id, sig = token.split(".", 2)
        if int(exp_str) < int(time.time()):
            return None
        payload = f"{recording_id}:{user_id}:{exp_str}"
        expected = hmac.new(settings.SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            return user_id
        return None
    except Exception:
        return None


def _parse_iso(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).replace(tzinfo=None)
    except Exception:
        return None


async def get_or_create_recording(meeting: Meeting, db: AsyncSession) -> MeetingRecording:
    res = await db.execute(select(MeetingRecording).where(MeetingRecording.meeting_id == meeting.id))
    rec = res.scalar_one_or_none()
    if rec:
        return rec

    agent_res = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting.id))
    agent = agent_res.scalar_one_or_none()

    initial_status = "waiting_for_consent" if meeting.consent_status != "granted" else "not_started"
    rec = MeetingRecording(
        meeting_id=meeting.id,
        host_user_id=meeting.host_user_id,
        provider_bot_id=agent.provider_bot_id if agent else None,
        status=initial_status,
        format="mp4",
        quality="720p",
        retention_days=settings.RECORDING_RETENTION_DAYS,
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)
    return rec


async def _collect_participants(meeting_id: uuid.UUID, db: AsyncSession) -> List[str]:
    res = await db.execute(
        select(TranscriptSegment.speaker_name)
        .where(TranscriptSegment.meeting_id == meeting_id)
        .distinct()
    )
    names = [r[0] for r in res.all() if r[0] and r[0] != "Unknown speaker"]
    return names


def map_lifecycle_to_recording_status(lifecycle_state: str, recall_code: Optional[str] = None) -> str:
    if recall_code in ("recording_permission_allowed", "in_call_recording"):
        return "recording"
    if recall_code in ("in_waiting_room", "ready", "joining_call", "in_call_not_recording"):
        return "starting"
    if recall_code == "call_ended":
        return "processing"
    if recall_code in ("bot_kicked_from_call", "fatal", "recording_permission_denied"):
        return "interrupted" if recall_code == "bot_kicked_from_call" else "failed"

    mapping = {
        "CREATED": "not_started",
        "JOIN_REQUESTED": "starting",
        "WAITING_FOR_ADMISSION": "starting",
        "JOINED": "starting",
        "CAPTURING_AUDIO": "recording",
        "TRANSCRIBING": "recording",
        "FINALIZING": "processing",
        "COMPLETED": "completed",
        "FAILED": "failed",
        "LEFT": "interrupted",
    }
    return mapping.get(lifecycle_state, "not_started")


async def _download_mp4_from_url(download_url: str, meeting_id: uuid.UUID) -> tuple[str, int]:
    storage_dir = _ensure_storage_dir()
    dest_path = os.path.abspath(os.path.join(storage_dir, f"{meeting_id}.mp4"))
    total_bytes = 0
    # Do NOT send Recall.ai Authorization header to S3 pre-signed URLs
    async with httpx.AsyncClient(follow_redirects=True, timeout=120) as client:
        async with client.stream("GET", download_url) as resp:
            resp.raise_for_status()
            with open(dest_path, "wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                    if chunk:
                        f.write(chunk)
                        total_bytes += len(chunk)
    return dest_path, total_bytes


async def sync_recording_from_recall(meeting: Meeting, db: AsyncSession) -> MeetingRecording:
    """
    Sync recording metadata and download completed MP4 from Recall.ai (GET /api/v1/bot/{id}/).
    Never fakes completed recordings if Recall.ai has not finished or failed.
    """
    rec = await get_or_create_recording(meeting, db)
    rec.participants = await _collect_participants(meeting.id, db)

    agent_res = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting.id))
    agent = agent_res.scalar_one_or_none()
    bot_id = rec.provider_bot_id or (agent.provider_bot_id if agent else None)
    if bot_id:
        rec.provider_bot_id = bot_id

    if not bot_id:
        rec.status = map_lifecycle_to_recording_status(meeting.lifecycle_state)
        await db.commit()
        await db.refresh(rec)
        return rec

    bot_data = await get_recall_bot_status(bot_id)
    if not bot_data:
        await db.commit()
        await db.refresh(rec)
        return rec

    status_changes = bot_data.get("status_changes") or []
    latest_code = status_changes[-1].get("code") if status_changes else None
    recordings = bot_data.get("recordings") or []

    if not recordings:
        if latest_code in ("done", "call_ended") or meeting.lifecycle_state == "COMPLETED":
            rec.status = "not_started"
            rec.error_message = "No video recording captured (bot was not admitted or meeting ended before recording started)."
        else:
            rec.status = map_lifecycle_to_recording_status(meeting.lifecycle_state, latest_code)
            if rec.status == "recording" and not rec.started_at:
                rec.started_at = datetime.utcnow()
        await db.commit()
        await db.refresh(rec)
        return rec

    r0 = recordings[-1]
    rec.provider_recording_id = r0.get("id") or rec.provider_recording_id
    r_status = (r0.get("status") or {}).get("code", "")
    started = _parse_iso(r0.get("started_at"))
    completed = _parse_iso(r0.get("completed_at"))
    if started:
        rec.started_at = started
    if completed:
        rec.completed_at = completed
    if rec.started_at and rec.completed_at:
        rec.duration_seconds = max(0, int((rec.completed_at - rec.started_at).total_seconds()))

    video_mixed = (r0.get("media_shortcuts") or {}).get("video_mixed") or {}
    download_url = (video_mixed.get("data") or {}).get("download_url")
    if download_url:
        rec.provider_download_url = download_url

    if r_status == "done" and download_url:
        if not rec.file_path or not os.path.exists(rec.file_path):
            try:
                rec.status = "processing"
                await db.commit()
                path, size_bytes = await _download_mp4_from_url(download_url, meeting.id)
                rec.file_path = path
                rec.file_size_bytes = size_bytes
                rec.status = "completed"
                rec.error_message = None
                db.add(AuditEvent(
                    actor_id=meeting.host_user_id,
                    meeting_id=meeting.id,
                    event_type="recording_stored",
                    metadata={"recording_id": str(rec.id), "size_bytes": size_bytes, "format": "mp4"},
                ))
            except Exception as e:
                logger.error(f"Failed to download Recall.ai MP4 for meeting {meeting.id}: {e}")
                rec.status = "failed"
                rec.error_message = f"Recording download failed: {str(e)}"
        else:
            rec.status = "completed"
    elif r_status == "failed":
        rec.status = "failed"
        rec.error_message = (r0.get("status") or {}).get("sub_code") or "Provider recording failed"
    elif r_status in ("recording", "in_progress"):
        rec.status = "recording"
    elif r_status in ("processing", "pending"):
        rec.status = "processing"
    else:
        rec.status = map_lifecycle_to_recording_status(meeting.lifecycle_state, latest_code)

    await db.commit()
    await db.refresh(rec)
    return rec


def serialize_recording(rec: MeetingRecording, meeting: Optional[Meeting], user_id: str) -> Dict[str, Any]:
    has_file = bool(rec.file_path and os.path.exists(rec.file_path))
    playback_url = None
    if has_file or rec.provider_download_url:
        tok = create_signed_stream_token(str(rec.id), user_id)
        playback_url = f"/api/recordings/{rec.id}/stream?token={tok}"

    return {
        "id": rec.id,
        "meeting_id": rec.meeting_id,
        "meeting_title": meeting.title if meeting else None,
        "meeting_provider": meeting.provider if meeting else None,
        "meeting_url": meeting.meeting_url if meeting else None,
        "status": rec.status,
        "format": rec.format,
        "quality": rec.quality,
        "file_size_bytes": rec.file_size_bytes,
        "duration_seconds": rec.duration_seconds,
        "participants": rec.participants or [],
        "started_at": rec.started_at,
        "completed_at": rec.completed_at,
        "retention_days": rec.retention_days,
        "error_message": rec.error_message,
        "playback_url": playback_url,
        "has_file": has_file,
        "created_at": rec.created_at,
        "updated_at": rec.updated_at,
    }
