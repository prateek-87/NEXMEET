"""
Recording REST APIs (/api/recordings/* and /api/meetings/{id}/recording*):
- List, filter, and sort user recordings
- Sync recording metadata & MP4 from Recall.ai
- Authenticated HTTP Range streaming (206 Partial Content) & secure download
- Synchronized transcript retrieval & deletion with audit logging
"""
import os
import re
from datetime import datetime
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Header, Query, Request
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from sqlalchemy import desc, asc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import AgentSession, AuditEvent, Meeting, MeetingRecording, TranscriptSegment, User
from app.services.meeting_service import MeetingService
from app.services.recording_service import (
    _download_mp4_from_url,
    get_or_create_recording,
    serialize_recording,
    sync_recording_from_recall,
    verify_signed_stream_token,
)
from app.services.rate_limiter import rate_limit_dependency
from app.utils.security import decode_token, get_current_user

recording_router = APIRouter(prefix="/api", tags=["recordings"])


async def _resolve_stream_user_id(
    recording_id: str,
    token: Optional[str],
    authorization: Optional[str],
) -> str:
    if token:
        uid = verify_signed_stream_token(token, recording_id)
        if uid:
            return uid
    if authorization and authorization.startswith("Bearer "):
        jwt_tok = authorization.removeprefix("Bearer ").strip()
        payload = decode_token(jwt_tok)
        uid = payload.get("sub")
        if uid:
            return str(uid)
    raise HTTPException(status_code=401, detail="Authentication required for recording playback")


@recording_router.get("/recordings")
async def list_recordings(
    q: Optional[str] = None,
    status: Optional[str] = None,
    meeting_id: Optional[uuid.UUID] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    sort: str = "newest",
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Auto-discover & sync any meetings with real Recall.ai bots that haven't finished downloading yet
    try:
        agent_meetings_res = await db.execute(
            select(Meeting, AgentSession)
            .join(AgentSession, AgentSession.meeting_id == Meeting.id)
            .where(
                Meeting.host_user_id == current_user.id,
                Meeting.provider != "mock",
                AgentSession.provider_bot_id.isnot(None),
            )
        )
        for m_obj, a_obj in agent_meetings_res.all():
            bot_id = (a_obj.provider_bot_id or "").strip()
            if not bot_id or bot_id.startswith("bot_"):
                continue
            existing_rec_res = await db.execute(
                select(MeetingRecording).where(MeetingRecording.meeting_id == m_obj.id)
            )
            existing_rec = existing_rec_res.scalar_one_or_none()
            needs_sync = (
                existing_rec is None
                or existing_rec.status in ("not_started", "starting", "recording", "processing")
                or (existing_rec.status == "completed" and (not existing_rec.file_path or not os.path.exists(existing_rec.file_path)))
            )
            if needs_sync:
                try:
                    await sync_recording_from_recall(m_obj, db)
                except Exception:
                    pass
    except Exception:
        pass

    stmt = (
        select(MeetingRecording, Meeting)
        .join(Meeting, MeetingRecording.meeting_id == Meeting.id)
        .where(
            MeetingRecording.host_user_id == current_user.id,
            Meeting.host_user_id == current_user.id,
        )
    )
    if status and status != "all":
        stmt = stmt.where(MeetingRecording.status == status)
    if meeting_id:
        stmt = stmt.where(MeetingRecording.meeting_id == meeting_id)
    if date_from:
        try:
            dt_from = datetime.fromisoformat(date_from)
            stmt = stmt.where(MeetingRecording.created_at >= dt_from)
        except Exception:
            pass
    if date_to:
        try:
            dt_to = datetime.fromisoformat(date_to)
            stmt = stmt.where(MeetingRecording.created_at <= dt_to)
        except Exception:
            pass

    order_col = asc(MeetingRecording.created_at) if sort == "oldest" else desc(MeetingRecording.created_at)
    stmt = stmt.order_by(order_col)

    res = await db.execute(stmt)
    rows = res.all()

    items = []
    q_low = (q or "").strip().lower()
    for rec, meeting in rows:
        if q_low:
            haystack = f"{meeting.title} {' '.join(rec.participants or [])}".lower()
            if q_low not in haystack:
                continue
        items.append(serialize_recording(rec, meeting, str(current_user.id)))
    return items


@recording_router.get("/meetings/{meeting_id}/recording")
async def get_meeting_recording(
    meeting_id: uuid.UUID,
    sync: bool = True,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meeting = await MeetingService.get_meeting(meeting_id, current_user.id, db)
    if sync and meeting.provider != "mock":
        rec = await sync_recording_from_recall(meeting, db)
    else:
        rec = await get_or_create_recording(meeting, db)
    return serialize_recording(rec, meeting, str(current_user.id))


@recording_router.post("/meetings/{meeting_id}/recording/sync")
async def sync_meeting_recording(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meeting = await MeetingService.get_meeting(meeting_id, current_user.id, db)
    rec = await sync_recording_from_recall(meeting, db)
    return serialize_recording(rec, meeting, str(current_user.id))


@recording_router.get("/recordings/{recording_id}")
async def get_recording_detail(
    recording_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MeetingRecording, Meeting)
        .join(Meeting, MeetingRecording.meeting_id == Meeting.id)
        .where(
            MeetingRecording.id == recording_id,
            MeetingRecording.host_user_id == current_user.id,
            Meeting.host_user_id == current_user.id,
        )
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="Recording not found")
    rec, meeting = row

    if (
        meeting.provider != "mock"
        and (
            rec.status in ("not_started", "processing", "recording", "starting")
            or not rec.file_path
            or not os.path.exists(rec.file_path)
        )
    ):
        rec = await sync_recording_from_recall(meeting, db)

    seg_res = await db.execute(
        select(TranscriptSegment)
        .where(TranscriptSegment.meeting_id == meeting.id, TranscriptSegment.is_final == True)
        .order_by(TranscriptSegment.sequence_no)
    )
    segments = list(seg_res.scalars().all())
    base_time = rec.started_at or (segments[0].start_time if segments else None)

    synced_segments = []
    for s in segments:
        offset_sec = 0
        if base_time and s.start_time:
            offset_sec = max(0, int((s.start_time - base_time).total_seconds()))
        synced_segments.append({
            "id": str(s.id),
            "sequence_no": s.sequence_no,
            "start_time": s.start_time.isoformat() if s.start_time else "",
            "offset_seconds": offset_sec,
            "speaker_id": s.speaker_id,
            "speaker_name": s.speaker_name,
            "source_language": s.source_language,
            "source_text": s.source_text,
            "translated_text": s.translated_text,
            "target_language": s.target_language,
            "translations": s.translations or {},
            "confidence": s.confidence,
        })

    return {
        "recording": serialize_recording(rec, meeting, str(current_user.id)),
        "segments": synced_segments,
    }


@recording_router.get("/recordings/{recording_id}/stream")
async def stream_recording(
    recording_id: uuid.UUID,
    request: Request,
    token: Optional[str] = Query(default=None),
    authorization: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    uid = await _resolve_stream_user_id(str(recording_id), token, authorization)
    res = await db.execute(
        select(MeetingRecording).where(
            MeetingRecording.id == recording_id,
            MeetingRecording.host_user_id == uuid.UUID(uid),
        )
    )
    rec = res.scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found or unauthorized")

    if not rec.file_path or not os.path.exists(rec.file_path):
        if rec.provider_download_url:
            try:
                path, size_bytes = await _download_mp4_from_url(rec.provider_download_url, rec.meeting_id)
                rec.file_path = path
                rec.file_size_bytes = size_bytes
                rec.status = "completed"
                await db.commit()
            except Exception:
                raise HTTPException(status_code=404, detail="Recording file is not available yet")
        else:
            raise HTTPException(status_code=404, detail="Recording file is not available yet")

    db.add(AuditEvent(
        actor_id=uuid.UUID(uid),
        meeting_id=rec.meeting_id,
        event_type="recording_played",
        metadata={"recording_id": str(rec.id)},
    ))
    await db.commit()

    file_size = os.path.getsize(rec.file_path)
    range_header = request.headers.get("range")
    if range_header:
        m = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if m:
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else min(start + 1024 * 1024 * 2 - 1, file_size - 1)
            end = min(end, file_size - 1)
            if start >= file_size:
                raise HTTPException(status_code=416, detail="Requested Range Not Satisfiable")
            chunk_len = end - start + 1

            def iter_range():
                with open(rec.file_path, "rb") as f:
                    f.seek(start)
                    remaining = chunk_len
                    while remaining > 0:
                        data = f.read(min(65536, remaining))
                        if not data:
                            break
                        remaining -= len(data)
                        yield data

            headers = {
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(chunk_len),
                "Content-Type": "video/mp4",
            }
            return StreamingResponse(iter_range(), status_code=206, headers=headers, media_type="video/mp4")

    return FileResponse(
        rec.file_path,
        media_type="video/mp4",
        headers={"Accept-Ranges": "bytes", "Content-Length": str(file_size)},
    )


@recording_router.get(
    "/recordings/{recording_id}/download",
    dependencies=[Depends(rate_limit_dependency("recording_download", "RATE_LIMIT_RECORDING_DOWNLOAD", tier="api", key_by="user"))],
)
async def download_recording(
    recording_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MeetingRecording, Meeting)
        .join(Meeting, MeetingRecording.meeting_id == Meeting.id)
        .where(
            MeetingRecording.id == recording_id,
            MeetingRecording.host_user_id == current_user.id,
            Meeting.host_user_id == current_user.id,
        )
    )
    row = res.first()
    if not row:
        raise HTTPException(status_code=404, detail="Recording not found")
    rec, meeting = row

    if not rec.file_path or not os.path.exists(rec.file_path):
        raise HTTPException(status_code=404, detail="Recording file is not available for download yet")

    db.add(AuditEvent(
        actor_id=current_user.id,
        meeting_id=rec.meeting_id,
        event_type="recording_downloaded",
        metadata={"recording_id": str(rec.id)},
    ))
    await db.commit()

    safe_title = re.sub(r"[^a-zA-Z0-9_-]+", "-", (meeting.title or "nexmeet-recording")).strip("-") or "nexmeet-recording"
    return FileResponse(
        rec.file_path,
        media_type="video/mp4",
        filename=f"{safe_title}.mp4",
    )


@recording_router.delete("/recordings/{recording_id}")
async def delete_recording(
    recording_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(MeetingRecording).where(
            MeetingRecording.id == recording_id,
            MeetingRecording.host_user_id == current_user.id,
        )
    )
    rec = res.scalar_one_or_none()
    if not rec:
        raise HTTPException(status_code=404, detail="Recording not found")

    if rec.file_path and os.path.exists(rec.file_path):
        try:
            os.remove(rec.file_path)
        except Exception:
            pass

    db.add(AuditEvent(
        actor_id=current_user.id,
        meeting_id=rec.meeting_id,
        event_type="recording_deleted",
        metadata={"recording_id": str(rec.id)},
    ))
    await db.delete(rec)
    await db.commit()
    return {"deleted": True, "id": str(recording_id)}
