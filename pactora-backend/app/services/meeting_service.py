import re
import uuid
from datetime import datetime
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from fastapi import HTTPException

from app.models import Meeting, AgentSession, AuditEvent
from app.schemas import MeetingCreate, MeetingOut
from app.utils.logger import get_logger

logger = get_logger(__name__)

PROVIDER_PATTERNS = {
    "zoom": r"zoom\.us/j/",
    "google_meet": r"meet\.google\.com/",
    "teams": r"teams\.microsoft\.com/",
    "mock": r"mock://|mock\.|localhost|example\.com",
}


def detect_provider(url: str) -> str:
    for provider, pattern in PROVIDER_PATTERNS.items():
        if re.search(pattern, url, re.IGNORECASE):
            return provider
    return "unknown"


class MeetingService:
    @staticmethod
    async def create_meeting(data: MeetingCreate, host_id: uuid.UUID, db: AsyncSession) -> Meeting:
        provider = detect_provider(data.meeting_url)
        if provider == "unknown":
            raise HTTPException(
                status_code=422,
                detail="Unsupported meeting URL. Supported: Zoom, Google Meet, Teams, or mock://",
            )

        from app.models import User
        user_res = await db.execute(select(User).where(User.id == host_id))
        host_user = user_res.scalar_one_or_none()
        target_lang = (
            data.target_language
            or (host_user.preferred_language if host_user else None)
            or "en"
        )

        meeting = Meeting(
            provider=provider,
            meeting_url=data.meeting_url,
            title=data.title or "Untitled Meeting",
            host_user_id=host_id,
            status="pending",
            consent_status="pending",
            source_language=(data.source_language or "auto").strip().lower(),
            transcription_language=(data.transcription_language or data.source_language or "auto").strip().lower(),
            target_language=target_lang,
        )
        db.add(meeting)
        await db.flush()

        agent_session = AgentSession(meeting_id=meeting.id)
        db.add(agent_session)

        audit = AuditEvent(
            actor_id=host_id,
            meeting_id=meeting.id,
            event_type="meeting_created",
            metadata={"provider": provider, "url": data.meeting_url},
        )
        db.add(audit)
        await db.commit()
        await db.refresh(meeting)
        return meeting

    @staticmethod
    async def get_meetings(user_id: uuid.UUID, db: AsyncSession) -> list[Meeting]:
        result = await db.execute(
            select(Meeting)
            .where(Meeting.host_user_id == user_id)
            .order_by(desc(Meeting.created_at))
            .limit(50)
        )
        return list(result.scalars().all())

    @staticmethod
    async def get_meeting(meeting_id: uuid.UUID, user_id: uuid.UUID, db: AsyncSession) -> Meeting:
        result = await db.execute(
            select(Meeting).where(Meeting.id == meeting_id, Meeting.host_user_id == user_id)
        )
        meeting = result.scalar_one_or_none()
        if not meeting:
            raise HTTPException(status_code=404, detail="Meeting not found")
        return meeting

    @staticmethod
    async def grant_consent(meeting_id: uuid.UUID, user_id: uuid.UUID, db: AsyncSession) -> Meeting:
        result = await db.execute(
            select(Meeting).where(Meeting.id == meeting_id, Meeting.host_user_id == user_id)
        )
        meeting = result.scalar_one_or_none()
        if not meeting:
            raise HTTPException(status_code=404, detail="Meeting not found")
        meeting.consent_status = "granted"
        audit = AuditEvent(actor_id=user_id, meeting_id=meeting_id, event_type="consent_granted")
        db.add(audit)
        await db.commit()
        await db.refresh(meeting)
        return meeting
