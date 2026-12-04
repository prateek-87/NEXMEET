"""
Normalized Meeting Participant Tracking Service.

Tracks real-time human participants and bots idempotently by provider_participant_id
without counting the NEXMEET bot as a human participant.
"""
from datetime import datetime
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import MeetingParticipant


def _is_nexmeet_bot(name: str, is_bot_flag: bool = False) -> bool:
    if is_bot_flag:
        return True
    low = (name or "").strip().lower()
    return low in ("naxmeet ai participant", "nexmeet ai participant", "naxmeet bot", "nexmeet bot")


async def upsert_participant_event(
    meeting_id: uuid.UUID,
    provider_participant_id: Optional[str],
    participant_name: Optional[str],
    event_type: str,
    db: AsyncSession,
    is_bot: bool = False,
) -> MeetingParticipant:
    """
    Idempotently create or update a MeetingParticipant record from provider events.
    `event_type` can be 'join', 'leave', 'update', or 'active'.
    """
    now = datetime.utcnow()
    clean_name = (participant_name or "").strip()
    pid = (provider_participant_id or "").strip()
    if not pid:
        pid = f"anon-{(clean_name or 'participant').lower().replace(' ', '-')[:32]}"

    bot_detected = _is_nexmeet_bot(clean_name, is_bot)
    display_name = clean_name or (f"Participant ({pid[:6]})" if pid else "Anonymous Participant")

    res = await db.execute(
        select(MeetingParticipant).where(
            MeetingParticipant.meeting_id == meeting_id,
            MeetingParticipant.provider_participant_id == pid,
        )
    )
    row = res.scalar_one_or_none()

    if not row:
        is_present = event_type != "leave"
        row = MeetingParticipant(
            meeting_id=meeting_id,
            provider_participant_id=pid,
            participant_name=display_name,
            is_bot=bot_detected,
            is_present=is_present,
            joined_at=now,
            left_at=now if not is_present else None,
            last_seen_at=now,
        )
        db.add(row)
    else:
        if clean_name and (row.participant_name.startswith("Participant (") or row.participant_name == "Anonymous Participant"):
            row.participant_name = clean_name
        if bot_detected:
            row.is_bot = True
        row.last_seen_at = now
        if event_type == "leave":
            row.is_present = False
            row.left_at = now
        elif event_type in ("join", "rejoin", "active"):
            row.is_present = True
            row.left_at = None

    await db.commit()
    await db.refresh(row)
    return row


async def get_meeting_participants_summary(meeting_id: uuid.UUID, db: AsyncSession) -> Dict[str, Any]:
    res = await db.execute(
        select(MeetingParticipant)
        .where(MeetingParticipant.meeting_id == meeting_id)
        .order_by(MeetingParticipant.joined_at)
    )
    rows: List[MeetingParticipant] = list(res.scalars().all())

    humans = [r for r in rows if not r.is_bot]
    present_humans = [r for r in humans if r.is_present]
    bots = [r for r in rows if r.is_bot]
    bot_present = any(b.is_present for b in bots)

    serialized = [
        {
            "id": str(r.id),
            "provider_participant_id": r.provider_participant_id,
            "speaker_id": r.provider_participant_id,
            "participant_name": r.participant_name,
            "speaker_name": r.participant_name,
            "is_bot": r.is_bot,
            "is_present": r.is_present,
            "joined_at": r.joined_at.isoformat() if r.joined_at else None,
            "left_at": r.left_at.isoformat() if r.left_at else None,
            "last_seen_at": r.last_seen_at.isoformat() if r.last_seen_at else None,
        }
        for r in humans
    ]

    return {
        "human_count": len(present_humans),
        "total_seen": len(humans),
        "bot_present": bot_present,
        "provider_available": len(rows) > 0,
        "participants": serialized,
    }
