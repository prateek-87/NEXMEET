"""
Foul & Abusive Language Moderation APIs:
- Meeting Moderation Report (host or admin only)
- Host/Admin Alert Preferences
- Admin Analytics Dashboard, False-Positive Review, & Custom Word-List Management
"""
from collections import Counter
from datetime import datetime
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import (
    AuditEvent,
    Meeting,
    ModerationAlertPreference,
    ModerationDetection,
    ModerationWordEntry,
    User,
)
from app.services.moderation_service import (
    CATEGORIES,
    SEVERITY_RANK,
    ensure_seed_words,
)
from app.utils.security import get_current_user, require_admin

moderation_router = APIRouter(prefix="/api", tags=["moderation"])


class AlertPreferenceUpdate(BaseModel):
    alerts_enabled: Optional[bool] = None
    min_alert_severity: Optional[str] = None
    confidence_threshold: Optional[float] = None


class DetectionReviewRequest(BaseModel):
    review_status: str  # confirmed_violation | false_positive | pending_review


class WordEntryCreate(BaseModel):
    term: str
    language: str = "en"  # en | hi | hinglish
    category: str = "profanity"
    default_severity: str = "medium"
    is_enabled: bool = True


class WordEntryUpdate(BaseModel):
    term: Optional[str] = None
    language: Optional[str] = None
    category: Optional[str] = None
    default_severity: Optional[str] = None
    is_enabled: Optional[bool] = None


def _serialize_detection(d: ModerationDetection) -> dict:
    return {
        "id": str(d.id),
        "meeting_id": str(d.meeting_id),
        "segment_id": str(d.segment_id) if d.segment_id else None,
        "sequence_no": d.sequence_no,
        "speaker_id": d.speaker_id,
        "speaker_name": d.speaker_name,
        "detected_at": d.detected_at.isoformat() if d.detected_at else None,
        "original_text": d.original_text,
        "detected_term": d.detected_term,
        "category": d.category,
        "severity": d.severity,
        "confidence": d.confidence,
        "language": d.language,
        "detection_status": d.detection_status,
        "review_status": d.review_status,
        "reviewed_at": d.reviewed_at.isoformat() if d.reviewed_at else None,
        "processing_latency_ms": d.processing_latency_ms,
        "alert_sent": d.alert_sent,
    }


def _serialize_word(w: ModerationWordEntry) -> dict:
    return {
        "id": str(w.id),
        "term": w.term,
        "language": w.language,
        "category": w.category,
        "default_severity": w.default_severity,
        "is_enabled": w.is_enabled,
        "version": w.version,
        "created_at": w.created_at.isoformat() if w.created_at else None,
        "updated_at": w.updated_at.isoformat() if w.updated_at else None,
    }


# ── Meeting-Level Report (Host or Admin Only) ─────────────────────────────────

@moderation_router.get("/meetings/{meeting_id}/moderation-report")
async def get_meeting_moderation_report(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = m_res.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    if meeting.host_user_id != current_user.id and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Only the meeting host or an administrator can view moderation reports.")

    res = await db.execute(
        select(ModerationDetection)
        .where(
            ModerationDetection.meeting_id == meeting_id,
            ModerationDetection.detection_status == "detected",
        )
        .order_by(desc(ModerationDetection.detected_at))
    )
    rows = list(res.scalars().all())

    by_category: Counter = Counter()
    by_severity: Counter = Counter()
    by_speaker: Counter = Counter()
    confirmed = 0
    false_positives = 0
    pending = 0

    for r in rows:
        by_category[r.category] += 1
        by_severity[r.severity] += 1
        by_speaker[r.speaker_name or "Unknown speaker"] += 1
        if r.review_status == "confirmed_violation":
            confirmed += 1
        elif r.review_status == "false_positive":
            false_positives += 1
        else:
            pending += 1

    return {
        "meeting_id": str(meeting.id),
        "meeting_title": meeting.title,
        "total_detected_incidents": len(rows),
        "confirmed_violations": confirmed,
        "false_positives": false_positives,
        "pending_review": pending,
        "category_counts": dict(by_category),
        "severity_distribution": dict(by_severity),
        "speaker_counts": dict(by_speaker),
        "incidents": [_serialize_detection(r) for r in rows],
    }


# ── Alert Preferences ─────────────────────────────────────────────────────────

@moderation_router.get("/moderation/preferences")
async def get_alert_preferences(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(ModerationAlertPreference).where(ModerationAlertPreference.user_id == current_user.id)
    )
    pref = res.scalar_one_or_none()
    if not pref:
        return {
            "alerts_enabled": True,
            "min_alert_severity": "high",
            "confidence_threshold": 0.60,
        }
    return {
        "alerts_enabled": pref.alerts_enabled,
        "min_alert_severity": pref.min_alert_severity,
        "confidence_threshold": pref.confidence_threshold,
    }


@moderation_router.put("/moderation/preferences")
async def update_alert_preferences(
    data: AlertPreferenceUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(ModerationAlertPreference).where(ModerationAlertPreference.user_id == current_user.id)
    )
    pref = res.scalar_one_or_none()
    if not pref:
        pref = ModerationAlertPreference(user_id=current_user.id)
        db.add(pref)

    if data.alerts_enabled is not None:
        pref.alerts_enabled = data.alerts_enabled
    if data.min_alert_severity is not None:
        sev = data.min_alert_severity.lower()
        if sev not in SEVERITY_RANK:
            raise HTTPException(status_code=400, detail="min_alert_severity must be low, medium, or high")
        pref.min_alert_severity = sev
    if data.confidence_threshold is not None:
        pref.confidence_threshold = max(0.3, min(0.99, float(data.confidence_threshold)))

    pref.updated_at = datetime.utcnow()
    await db.commit()
    await db.refresh(pref)
    return {
        "alerts_enabled": pref.alerts_enabled,
        "min_alert_severity": pref.min_alert_severity,
        "confidence_threshold": pref.confidence_threshold,
    }


# ── Admin Analytics & Review ──────────────────────────────────────────────────

@moderation_router.get("/admin/moderation/analytics")
async def get_admin_moderation_analytics(
    q: Optional[str] = None,
    category: Optional[str] = None,
    severity: Optional[str] = None,
    language: Optional[str] = None,
    review_status: Optional[str] = None,
    meeting_id: Optional[uuid.UUID] = None,
    limit: int = Query(default=100, ge=1, le=500),
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(ModerationDetection, Meeting.title)
        .join(Meeting, ModerationDetection.meeting_id == Meeting.id)
        .where(ModerationDetection.detection_status == "detected")
        .order_by(desc(ModerationDetection.detected_at))
    )
    if category and category != "all":
        stmt = stmt.where(ModerationDetection.category == category)
    if severity and severity != "all":
        stmt = stmt.where(ModerationDetection.severity == severity)
    if language and language != "all":
        stmt = stmt.where(ModerationDetection.language == language)
    if review_status and review_status != "all":
        stmt = stmt.where(ModerationDetection.review_status == review_status)
    if meeting_id:
        stmt = stmt.where(ModerationDetection.meeting_id == meeting_id)

    res = await db.execute(stmt.limit(limit))
    rows = res.all()

    by_category: Counter = Counter()
    by_severity: Counter = Counter()
    by_speaker: Counter = Counter()
    by_meeting: dict[str, dict] = {}
    confirmed = 0
    false_positives = 0
    detections = []

    q_low = (q or "").strip().lower()
    for det, m_title in rows:
        if q_low:
            hay = f"{det.original_text} {det.detected_term} {det.speaker_name} {m_title}".lower()
            if q_low not in hay:
                continue

        by_category[det.category] += 1
        by_severity[det.severity] += 1
        by_speaker[det.speaker_name or "Unknown speaker"] += 1
        if det.review_status == "confirmed_violation":
            confirmed += 1
        elif det.review_status == "false_positive":
            false_positives += 1

        mid = str(det.meeting_id)
        if mid not in by_meeting:
            by_meeting[mid] = {"meeting_id": mid, "meeting_title": m_title, "total": 0, "high": 0, "confirmed": 0}
        by_meeting[mid]["total"] += 1
        if det.severity == "high":
            by_meeting[mid]["high"] += 1
        if det.review_status == "confirmed_violation":
            by_meeting[mid]["confirmed"] += 1

        item = _serialize_detection(det)
        item["meeting_title"] = m_title
        detections.append(item)

    return {
        "total_detections": len(detections),
        "confirmed_violations": confirmed,
        "false_positives": false_positives,
        "by_category": dict(by_category),
        "by_severity": dict(by_severity),
        "by_speaker": dict(by_speaker),
        "by_meeting": list(by_meeting.values()),
        "timeline": detections,
    }


@moderation_router.patch("/admin/moderation/detections/{detection_id}/review")
async def review_detection(
    detection_id: uuid.UUID,
    data: DetectionReviewRequest,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if data.review_status not in ("confirmed_violation", "false_positive", "pending_review"):
        raise HTTPException(status_code=400, detail="Invalid review_status")

    res = await db.execute(select(ModerationDetection).where(ModerationDetection.id == detection_id))
    det = res.scalar_one_or_none()
    if not det:
        raise HTTPException(status_code=404, detail="Detection not found")

    det.review_status = data.review_status
    det.reviewed_by = current_user.id
    det.reviewed_at = datetime.utcnow()
    db.add(AuditEvent(
        actor_id=current_user.id,
        meeting_id=det.meeting_id,
        event_type="moderation_detection_reviewed",
        metadata={"detection_id": str(det.id), "review_status": data.review_status},
    ))
    await db.commit()
    await db.refresh(det)
    return _serialize_detection(det)


# ── Custom Word-List Management (Admin Only) ──────────────────────────────────

@moderation_router.get("/admin/moderation/words")
async def list_moderation_words(
    language: Optional[str] = None,
    category: Optional[str] = None,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    await ensure_seed_words(db)
    stmt = select(ModerationWordEntry).order_by(desc(ModerationWordEntry.updated_at))
    if language and language != "all":
        stmt = stmt.where(ModerationWordEntry.language == language)
    if category and category != "all":
        stmt = stmt.where(ModerationWordEntry.category == category)

    res = await db.execute(stmt)
    words = list(res.scalars().all())
    max_version = max((w.version for w in words), default=1)
    return {"version": max_version, "words": [_serialize_word(w) for w in words]}


@moderation_router.post("/admin/moderation/words", status_code=201)
async def add_moderation_word(
    data: WordEntryCreate,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    term = data.term.strip().lower()
    if not term:
        raise HTTPException(status_code=400, detail="Term cannot be empty")
    if data.category not in CATEGORIES:
        raise HTTPException(status_code=400, detail=f"Invalid category. Must be one of: {', '.join(CATEGORIES)}")
    if data.default_severity not in SEVERITY_RANK:
        raise HTTPException(status_code=400, detail="default_severity must be low, medium, or high")

    res = await db.execute(select(ModerationWordEntry.version).order_by(desc(ModerationWordEntry.version)).limit(1))
    latest_ver = (res.scalar_one_or_none() or 0) + 1

    entry = ModerationWordEntry(
        term=term,
        language=data.language.lower(),
        category=data.category,
        default_severity=data.default_severity.lower(),
        is_enabled=data.is_enabled,
        version=latest_ver,
        created_by=current_user.id,
    )
    db.add(entry)
    db.add(AuditEvent(
        actor_id=current_user.id,
        event_type="moderation_word_added",
        metadata={"term": term, "language": entry.language, "category": entry.category, "version": latest_ver},
    ))
    await db.commit()
    await db.refresh(entry)
    return _serialize_word(entry)


@moderation_router.patch("/admin/moderation/words/{word_id}")
async def update_moderation_word(
    word_id: uuid.UUID,
    data: WordEntryUpdate,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(ModerationWordEntry).where(ModerationWordEntry.id == word_id))
    entry = res.scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Word entry not found")

    if data.term is not None:
        entry.term = data.term.strip().lower()
    if data.language is not None:
        entry.language = data.language.strip().lower()
    if data.category is not None:
        if data.category not in CATEGORIES:
            raise HTTPException(status_code=400, detail="Invalid category")
        entry.category = data.category
    if data.default_severity is not None:
        if data.default_severity not in SEVERITY_RANK:
            raise HTTPException(status_code=400, detail="Invalid severity")
        entry.default_severity = data.default_severity
    if data.is_enabled is not None:
        entry.is_enabled = data.is_enabled

    entry.version = (entry.version or 1) + 1
    entry.updated_at = datetime.utcnow()
    db.add(AuditEvent(
        actor_id=current_user.id,
        event_type="moderation_word_updated",
        metadata={"word_id": str(entry.id), "is_enabled": entry.is_enabled, "version": entry.version},
    ))
    await db.commit()
    await db.refresh(entry)
    return _serialize_word(entry)


@moderation_router.delete("/admin/moderation/words/{word_id}")
async def delete_moderation_word(
    word_id: uuid.UUID,
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(ModerationWordEntry).where(ModerationWordEntry.id == word_id))
    entry = res.scalar_one_or_none()
    if not entry:
        raise HTTPException(status_code=404, detail="Word entry not found")

    term = entry.term
    db.add(AuditEvent(
        actor_id=current_user.id,
        event_type="moderation_word_deleted",
        metadata={"word_id": str(entry.id), "term": term},
    ))
    await db.delete(entry)
    await db.commit()
    return {"deleted": True, "id": str(word_id)}
