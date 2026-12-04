"""
API Routes — Auth, Users, Meetings, Transcript, Chat, MoM, Actions
"""
import uuid
from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Request
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc

from app.database import get_db
from app.models import User, Meeting, AgentSession, TranscriptSegment, MoM, ActionItem, AuditEvent, MeetingChatMessage, MeetingParticipantPreference
from app.schemas import (
    UserRegister, UserLogin, TokenResponse, RefreshRequest, UserOut, UserUpdate,
    MeetingCreate, MeetingLanguageUpdate, MeetingOut, MeetingWithAgentOut, AgentStatusOut,
    TranscriptSegmentOut, ChatRequest, ChatResponse, ChatMessageOut, DynamicSuggestionsOut,
    ParticipantPreferenceUpdate, ParticipantPreferenceOut,
    CatchUpRequest, CatchUpOut, MoMOut, MoMUpdate, ActionItemOut, ActionItemUpdate,
)
from app.services.auth_service import AuthService
from app.services.meeting_service import MeetingService
from app.services.ai_service import (
    generate_mom,
    ask_ai_chat,
    generate_dynamic_suggestions,
    get_tasks_assigned_to_user,
    should_refresh_suggestions,
)
from app.services.rate_limiter import rate_limit_dependency
from app.utils.security import get_current_user, require_admin
from app.utils.logger import get_logger

logger = get_logger(__name__)

# ============================================================
# AUTH ROUTER
# ============================================================
auth_router = APIRouter(prefix="/api/auth", tags=["auth"])


@auth_router.post(
    "/register",
    response_model=UserOut,
    dependencies=[Depends(rate_limit_dependency("auth_register", "RATE_LIMIT_REGISTER", tier="auth", key_by="ip"))],
)
async def register(data: UserRegister, db: AsyncSession = Depends(get_db)):
    user = await AuthService.register(data, db)
    return user


@auth_router.post(
    "/login",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit_dependency("auth_login", "RATE_LIMIT_LOGIN", tier="auth", key_by="ip"))],
)
async def login(data: UserLogin, db: AsyncSession = Depends(get_db)):
    return await AuthService.login(data, db)


@auth_router.post(
    "/refresh",
    response_model=TokenResponse,
    dependencies=[Depends(rate_limit_dependency("auth_refresh", "RATE_LIMIT_REFRESH", tier="auth", key_by="ip"))],
)
async def refresh(data: RefreshRequest, db: AsyncSession = Depends(get_db)):
    return await AuthService.refresh(data.refresh_token, db)


@auth_router.post(
    "/password-reset",
    dependencies=[Depends(rate_limit_dependency("auth_password_reset", "RATE_LIMIT_PASSWORD_RESET", tier="auth", key_by="ip"))],
)
async def request_password_reset(payload: dict):
    # Generic non-enumerating response; rate-limited to 3 req / 15 min per IP
    email = str(payload.get("email", "")).strip()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Valid email address is required")
    return {"status": "ok", "message": "If an account exists for that email, password reset instructions have been queued."}


# ============================================================
# USER ROUTER
# ============================================================
user_router = APIRouter(prefix="/api/users", tags=["users"])


@user_router.get("/me", response_model=UserOut)
async def get_me(current_user: User = Depends(get_current_user)):
    return current_user


@user_router.patch("/me", response_model=UserOut)
async def update_me(
    data: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if data.name is not None:
        cleaned_name = data.name.strip()
        if not cleaned_name:
            raise HTTPException(status_code=422, detail="Name cannot be empty")
        current_user.name = cleaned_name
    if data.preferred_language:
        current_user.preferred_language = data.preferred_language
    await db.commit()
    await db.refresh(current_user)
    return current_user


@user_router.get("/activity")
async def get_user_login_activity(
    current_user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import func
    users_res = await db.execute(select(User).order_by(desc(User.created_at)))
    all_users = list(users_res.scalars().all())

    login_events_res = await db.execute(
        select(AuditEvent)
        .where(AuditEvent.event_type == "user_login")
        .order_by(desc(AuditEvent.created_at))
    )
    login_events = list(login_events_res.scalars().all())

    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    today_logins = sum(1 for ev in login_events if ev.created_at >= today_start)
    last_login_at = login_events[0].created_at.isoformat() if login_events else None

    per_user_counts: dict[str, int] = {}
    per_user_last: dict[str, str] = {}
    unique_actors: set[str] = set()
    for ev in login_events:
        if ev.actor_id:
            uid = str(ev.actor_id)
            unique_actors.add(uid)
            per_user_counts[uid] = per_user_counts.get(uid, 0) + 1
            if uid not in per_user_last:
                per_user_last[uid] = ev.created_at.isoformat()

    return {
        "total_registered_users": len(all_users),
        "total_logins": len(login_events),
        "unique_logged_in_users": len(unique_actors),
        "today_logins": today_logins,
        "last_login_at": last_login_at,
        "recent_logins": [
            {
                "id": str(ev.id),
                "user_id": str(ev.actor_id) if ev.actor_id else None,
                "name": (ev.metadata or {}).get("name", "User"),
                "email": (ev.metadata or {}).get("email", ""),
                "timestamp": ev.created_at.isoformat(),
            }
            for ev in login_events[:15]
        ],
        "users": [
            {
                "id": str(u.id),
                "name": u.name,
                "email": u.email,
                "preferred_language": u.preferred_language,
                "role": u.role,
                "created_at": u.created_at.isoformat(),
                "login_count": per_user_counts.get(str(u.id), 0),
                "last_login_at": per_user_last.get(str(u.id)),
            }
            for u in all_users[:50]
        ],
    }


# ============================================================
# MEETING ROUTER
# ============================================================
meeting_router = APIRouter(prefix="/api/meetings", tags=["meetings"])

# Store running agent tasks
_agent_tasks: dict = {}


@meeting_router.post("", response_model=MeetingOut, status_code=201)
async def create_meeting(
    data: MeetingCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meeting = await MeetingService.create_meeting(data, current_user.id, db)
    return meeting


@meeting_router.get("", response_model=List[MeetingOut])
async def list_meetings(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await MeetingService.get_meetings(current_user.id, db)


@meeting_router.get("/{meeting_id}", response_model=MeetingWithAgentOut)
async def get_meeting(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meeting = await MeetingService.get_meeting(meeting_id, current_user.id, db)
    result = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting_id))
    agent = result.scalar_one_or_none()
    return {**meeting.__dict__, "agent": agent}


@meeting_router.post("/{meeting_id}/consent")
async def grant_consent(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meeting = await MeetingService.grant_consent(meeting_id, current_user.id, db)
    return {"consent_status": meeting.consent_status}


@meeting_router.patch("/{meeting_id}/language")
async def update_meeting_language(
    meeting_id: uuid.UUID,
    data: MeetingLanguageUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.translation_service import normalize_lang_code
    meeting = await MeetingService.get_meeting(meeting_id, current_user.id, db)
    meeting.target_language = normalize_lang_code(data.target_language)
    await db.commit()
    await db.refresh(meeting)
    return {"target_language": meeting.target_language}


@meeting_router.post(
    "/{meeting_id}/retranslate",
    dependencies=[Depends(rate_limit_dependency("ai_retranslate", "RATE_LIMIT_AI_SUMMARY_MOM", tier="ai", key_by="user"))],
)
async def retranslate_meeting_segments(
    meeting_id: uuid.UUID,
    target_language: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.translation_service import translate_segment_text, normalize_lang_code
    from app.services.elevenlabs_service import is_audio_language_supported, synthesize_translated_audio
    from app.websocket.manager import manager

    meeting = await MeetingService.get_meeting(meeting_id, current_user.id, db)
    tgt = normalize_lang_code(target_language or meeting.target_language or "en")
    if target_language:
        meeting.target_language = tgt

    res = await db.execute(
        select(TranscriptSegment)
        .where(TranscriptSegment.meeting_id == meeting_id, TranscriptSegment.is_final == True)
        .order_by(TranscriptSegment.sequence_no)
    )
    segments = list(res.scalars().all())

    updated_count = 0
    failed_count = 0
    for seg in segments:
        tr = await translate_segment_text(seg.source_text, seg.source_language, tgt)
        seg.target_language = tr["target_language"]
        seg.translated_text = tr["translated_text"]
        seg.translation_status = tr["translation_status"]
        seg.translation_error = tr["error"]
        translations_map = dict(seg.translations or {})
        if tr["translation_status"] == "completed" and tr["translated_text"]:
            translations_map[tgt] = tr["translated_text"]
            updated_count += 1
            if is_audio_language_supported(tgt) and tgt != normalize_lang_code(seg.source_language):
                synth = await synthesize_translated_audio(tr["translated_text"], tgt, str(seg.id), str(meeting_id))
                if synth.get("ok"):
                    aud_langs = list(seg.audio_languages or [])
                    if tgt not in aud_langs:
                        aud_langs.append(tgt)
                    seg.audio_languages = aud_langs
        else:
            failed_count += 1
        seg.translations = translations_map

        await manager.broadcast_to_meeting(str(meeting_id), {
            "type": "transcript_translation_updated",
            "meeting_id": str(meeting_id),
            "segment_id": str(seg.id),
            "id": str(seg.id),
            "sequence_no": seg.sequence_no,
            "translated_text": seg.translated_text,
            "target_language": seg.target_language,
            "translations": seg.translations,
            "translation_status": seg.translation_status,
            "translation_error": seg.translation_error,
            "audio_languages": seg.audio_languages or [],
        })

    await db.commit()
    return {
        "target_language": tgt,
        "total": len(segments),
        "updated": updated_count,
        "failed": failed_count,
    }


@meeting_router.get("/{meeting_id}/preferences", response_model=ParticipantPreferenceOut)
async def get_participant_preferences(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.language_bridge_service import get_or_create_participant_preference
    m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    if not m_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Meeting not found")
    return await get_or_create_participant_preference(meeting_id, current_user.id, db)


@meeting_router.patch("/{meeting_id}/preferences", response_model=ParticipantPreferenceOut)
async def update_participant_preferences(
    meeting_id: uuid.UUID,
    data: ParticipantPreferenceUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.language_bridge_service import get_or_create_participant_preference
    from app.services.translation_service import normalize_lang_code
    from app.websocket.manager import manager

    m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = m_res.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    pref = await get_or_create_participant_preference(meeting_id, current_user.id, db)
    updates = data.model_dump(exclude_none=True)
    if "audio_language" in updates:
        updates["audio_language"] = normalize_lang_code(updates["audio_language"])
    if "caption_language" in updates:
        updates["caption_language"] = normalize_lang_code(updates["caption_language"])
    for field, val in updates.items():
        setattr(pref, field, val)

    # Keep host meeting.target_language aligned with host caption_language if host updates it
    if meeting.host_user_id == current_user.id and "caption_language" in updates:
        meeting.target_language = updates["caption_language"]

    await db.commit()
    await db.refresh(pref)

    await manager.broadcast_to_meeting(str(meeting_id), {
        "type": "participant_language_updated",
        "meeting_id": str(meeting_id),
        "participant_id": str(current_user.id),
        "audio_language": pref.audio_language,
        "caption_language": pref.caption_language,
        "audio_mode": pref.audio_mode,
        "original_audio_enabled": pref.original_audio_enabled,
        "translated_audio_enabled": pref.translated_audio_enabled,
        "is_muted": pref.is_muted,
        "captions_visible": pref.captions_visible,
        "timestamp": datetime.utcnow().isoformat(),
        "status": "updated",
    })
    return pref


@meeting_router.get("/{meeting_id}/segments/{segment_id}/audio")
async def get_segment_audio(
    meeting_id: uuid.UUID,
    segment_id: uuid.UUID,
    lang: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.elevenlabs_service import get_cached_audio, synthesize_translated_audio
    from app.services.language_bridge_service import get_or_create_participant_preference
    from app.services.translation_service import normalize_lang_code, translate_segment_text

    m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = m_res.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    # Verify participant has access (host or registered participant preference)
    if meeting.host_user_id != current_user.id:
        p_res = await db.execute(
            select(MeetingParticipantPreference).where(
                MeetingParticipantPreference.meeting_id == meeting_id,
                MeetingParticipantPreference.user_id == current_user.id,
            )
        )
        if not p_res.scalar_one_or_none():
            raise HTTPException(status_code=403, detail="Not authorized for this meeting audio")

    seg_res = await db.execute(
        select(TranscriptSegment).where(
            TranscriptSegment.id == segment_id,
            TranscriptSegment.meeting_id == meeting_id,
        )
    )
    seg = seg_res.scalar_one_or_none()
    if not seg:
        raise HTTPException(status_code=404, detail="Transcript segment not found")

    if not lang:
        pref = await get_or_create_participant_preference(meeting_id, current_user.id, db)
        target_lang = normalize_lang_code(pref.audio_language)
    else:
        target_lang = normalize_lang_code(lang)

    audio_bytes = get_cached_audio(str(segment_id), target_lang)
    if audio_bytes is None:
        text_for_tts = (seg.translations or {}).get(target_lang)
        if not text_for_tts:
            if normalize_lang_code(seg.source_language) == target_lang:
                text_for_tts = seg.source_text
            else:
                tr = await translate_segment_text(seg.source_text, seg.source_language, target_lang)
                if tr["translation_status"] != "completed" or not tr["translated_text"]:
                    raise HTTPException(status_code=502, detail=tr.get("error") or "Translation unavailable")
                text_for_tts = tr["translated_text"]
        synth = await synthesize_translated_audio(text_for_tts, target_lang, str(segment_id), str(meeting_id))
        if not synth.get("ok"):
            raise HTTPException(status_code=502, detail=synth.get("error") or "ElevenLabs TTS failed")
        audio_bytes = get_cached_audio(str(segment_id), target_lang)
        if audio_bytes is None:
            raise HTTPException(status_code=500, detail="Synthesized audio missing from cache")

    return Response(content=audio_bytes, media_type="audio/mpeg")


@meeting_router.get("/languages/supported")
async def get_supported_languages():
    from app.services.elevenlabs_service import ELEVENLABS_AUDIO_LANGUAGES, CAPTION_LANGUAGES
    from app.services.translation_service import validate_translation_provider_config
    return {
        "audio_languages": ELEVENLABS_AUDIO_LANGUAGES,
        "caption_languages": CAPTION_LANGUAGES,
        "tts_model": "eleven_multilingual_v2",
        "translation_provider": validate_translation_provider_config(),
    }


@meeting_router.post("/{meeting_id}/agent/join")
async def request_agent_join(
    meeting_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Meeting).where(Meeting.id == meeting_id, Meeting.host_user_id == current_user.id)
    )
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    if meeting.consent_status != "granted":
        raise HTTPException(status_code=403, detail="Consent must be granted before agent can join")

    meeting.status = "active"
    meeting.start_time = datetime.utcnow()
    await db.commit()

    # Dispatch via provider connector
    from app.services.provider_service import dispatch_cloud_bot
    dispatch_result = await dispatch_cloud_bot(
        str(meeting_id),
        meeting.meeting_url,
        meeting.provider,
        transcription_language=meeting.transcription_language or meeting.source_language or "auto",
    )

    if dispatch_result["mode"] == "mock":
        import asyncio
        from app.workers.agent_worker import run_agent
        from app.database import AsyncSessionLocal

        task_key = str(meeting_id)
        if task_key not in _agent_tasks or _agent_tasks[task_key].done():
            task = asyncio.create_task(run_agent(str(meeting_id), AsyncSessionLocal))
            _agent_tasks[task_key] = task
        return {"status": "agent_joining", "mode": "mock", "meeting_id": str(meeting_id)}

    if dispatch_result["mode"] == "recall":
        meeting.lifecycle_state = "JOIN_REQUESTED"
        agent_res = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting_id))
        agent = agent_res.scalar_one_or_none()
        if agent:
            agent.agent_status = "connecting"
            agent.provider_bot_id = dispatch_result.get("bot_id")
            agent.last_error = None
        await db.commit()
        from app.services.recording_service import get_or_create_recording
        rec = await get_or_create_recording(meeting, db)
        rec.provider_bot_id = dispatch_result.get("bot_id")
        rec.status = "starting"
        await db.commit()
        return {
            "status": "agent_joining",
            "lifecycle_state": "JOIN_REQUESTED",
            "mode": "recall",
            "bot_id": dispatch_result.get("bot_id"),
            "meeting_id": str(meeting_id),
        }

    # Unconfigured or failed real provider — never mark as active or completed
    meeting.status = "failed"
    meeting.lifecycle_state = "FAILED"
    meeting.failure_reason = dispatch_result.get("message")
    agent_res = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting_id))
    agent = agent_res.scalar_one_or_none()

    # 0. Handle participant_events.* (join / leave / update) idempotently in DB
    if event_type.startswith("participant_events."):
        from app.services.participant_service import get_meeting_participants_summary, upsert_participant_event
        p_data = payload.get("data", {}).get("data", {}) or payload.get("data", {})
        part = p_data.get("participant") or p_data
        p_name = (part.get("name") or "").strip()
        p_id = str(part.get("id") or "")
        ev_kind = "leave" if event_type == "participant_events.leave" else ("update" if event_type == "participant_events.update" else "join")
        await upsert_participant_event(
            meeting_id=meeting_id,
            provider_participant_id=p_id,
            participant_name=p_name,
            event_type=ev_kind,
            db=db,
            is_bot=bool(part.get("is_bot", False)),
        )
        summary = await get_meeting_participants_summary(meeting_id, db)
        await manager.broadcast_to_meeting(str(meeting_id), {
            "type": "participants_updated",
            **summary,
        })
        return {"ok": True, "event": event_type, "human_count": summary["human_count"]}
    if agent:
        agent.agent_status = "disconnected"
        agent.last_error = dispatch_result.get("message")
    await db.commit()
    return {
        "status": "unconfigured" if dispatch_result["mode"] == "unconfigured" else "failed",
        "lifecycle_state": "FAILED",
        "error_code": dispatch_result.get("error_code", "PROVIDER_NOT_CONFIGURED"),
        "missing_env": dispatch_result.get("missing_env", []),
        "mode": dispatch_result["mode"],
        "message": dispatch_result.get("message"),
        "meeting_id": str(meeting_id),
    }


@meeting_router.post("/{meeting_id}/webhooks/recall")
async def recall_transcript_webhook(
    meeting_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Ingest authenticated Recall.ai real-time webhooks:
    - bot.status_change (lifecycle transitions)
    - transcript.data / transcript.partial_data (real speaker-attributed audio transcripts)
    """
    from sqlalchemy import func
    from app.services.provider_service import map_recall_status_to_lifecycle, verify_recall_webhook_signature
    from app.websocket.manager import manager

    raw_body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    if not verify_recall_webhook_signature(headers, raw_body):
        raise HTTPException(status_code=401, detail="Invalid Recall.ai webhook signature")

    payload = await request.json()
    event_type = payload.get("event", "")
    provider_event_id = headers.get("webhook-id") or payload.get("data", {}).get("id")

    m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = m_res.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    agent_res = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting_id))
    agent = agent_res.scalar_one_or_none()

    # 0. Handle participant_events.* (join / leave / update) idempotently in DB
    if event_type.startswith("participant_events."):
        from app.services.participant_service import get_meeting_participants_summary, upsert_participant_event
        p_data = payload.get("data", {}).get("data", {}) or payload.get("data", {})
        part = p_data.get("participant") or p_data
        p_name = (part.get("name") or "").strip()
        p_id = str(part.get("id") or "")
        ev_kind = "leave" if event_type == "participant_events.leave" else ("update" if event_type == "participant_events.update" else "join")
        await upsert_participant_event(
            meeting_id=meeting_id,
            provider_participant_id=p_id,
            participant_name=p_name,
            event_type=ev_kind,
            db=db,
            is_bot=bool(part.get("is_bot", False)),
        )
        summary = await get_meeting_participants_summary(meeting_id, db)
        await manager.broadcast_to_meeting(str(meeting_id), {
            "type": "participants_updated",
            **summary,
        })
        return {"ok": True, "event": event_type, "human_count": summary["human_count"]}

    # 1. Handle bot.status_change lifecycle events
    if event_type == "bot.status_change":
        status_data = payload.get("data", {}).get("data", {}) or payload.get("data", {})
        recall_code = status_data.get("code", "")
        sub_code = status_data.get("sub_code")
        lifecycle = map_recall_status_to_lifecycle(recall_code)
        meeting.lifecycle_state = lifecycle

        now = datetime.utcnow()
        if lifecycle in ("JOINED", "CAPTURING_AUDIO", "TRANSCRIBING"):
            meeting.status = "active"
            if agent:
                agent.agent_status = "connected"
                agent.heartbeat_at = now
        elif lifecycle in ("JOIN_REQUESTED", "WAITING_FOR_ADMISSION"):
            if agent:
                agent.agent_status = "connecting"
                agent.heartbeat_at = now
        elif lifecycle == "FAILED":
            meeting.status = "failed"
            meeting.failure_reason = f"Bot failed ({recall_code}{': ' + sub_code if sub_code else ''})"
            if agent:
                agent.agent_status = "disconnected"
                agent.last_error = meeting.failure_reason
        elif lifecycle in ("COMPLETED", "LEFT"):
            meeting.status = "ended"
            meeting.end_time = now
            if agent:
                agent.agent_status = "ended"

        from app.services.recording_service import get_or_create_recording, map_lifecycle_to_recording_status
        rec = await get_or_create_recording(meeting, db)
        rec.status = map_lifecycle_to_recording_status(lifecycle, recall_code)
        if rec.status == "recording" and not rec.started_at:
            rec.started_at = now
        if rec.status in ("completed", "processing", "interrupted", "failed"):
            rec.completed_at = rec.completed_at or now
            if rec.started_at and rec.completed_at:
                rec.duration_seconds = max(0, int((rec.completed_at - rec.started_at).total_seconds()))
        await db.commit()

        if recall_code in ("done", "call_ended"):
            import asyncio
            asyncio.create_task(_bg_sync_recording(meeting_id))

        await manager.broadcast_to_meeting(str(meeting_id), {
            "type": "agent_status",
            "status": agent.agent_status if agent else "unknown",
            "lifecycle_state": meeting.lifecycle_state,
            "failure_reason": meeting.failure_reason,
            "timestamp": now.isoformat(),
        })
        return {"ok": True, "lifecycle_state": meeting.lifecycle_state}

    # 2. Stop accepting new audio once meeting is finalizing/ended/failed
    if meeting.lifecycle_state in ("FINALIZING", "COMPLETED", "FAILED", "LEFT") or meeting.status == "ended":
        return {"ok": True, "ignored": "session_closed"}

    # 3. Extract transcript data (Recall.ai real-time transcript.data / transcript.partial_data)
    data_obj = payload.get("data", {})
    inner = data_obj.get("data", {})
    words = inner.get("words") or data_obj.get("transcript", {}).get("words", [])
    text = " ".join(w.get("text", "") for w in words).strip() or data_obj.get("transcript", {}).get("text", "").strip()
    if not text:
        return {"ok": True}

    participant = inner.get("participant") or {}
    raw_speaker = participant.get("name") or data_obj.get("transcript", {}).get("speaker")
    speaker = raw_speaker.strip() if isinstance(raw_speaker, str) and raw_speaker.strip() else "Unknown speaker"
    speaker_id = str(participant.get("id") or f"recall-{speaker.lower().replace(' ', '-')[:16]}")
    language_detected = inner.get("language_code") or "en"
    is_partial = event_type == "transcript.partial_data"
    now = datetime.utcnow()

    if is_partial:
        await manager.broadcast_to_meeting(str(meeting_id), {
            "type": "partial_transcript",
            "speaker_id": speaker_id,
            "speaker_name": speaker,
            "source_text": text,
            "language_detected": language_detected,
            "timestamp": now.isoformat(),
        })
        return {"ok": True, "partial": True}

    # Idempotent deduplication by provider_event_id
    if provider_event_id:
        dup_res = await db.execute(
            select(TranscriptSegment).where(
                TranscriptSegment.meeting_id == meeting_id,
                TranscriptSegment.provider_event_id == str(provider_event_id),
            )
        )
        if dup_res.scalar_one_or_none():
            return {"ok": True, "deduplicated": True}

    from app.services.language_bridge_service import route_segment_for_participants

    seq_res = await db.execute(
        select(func.max(TranscriptSegment.sequence_no)).where(TranscriptSegment.meeting_id == meeting_id)
    )
    next_seq = (seq_res.scalar_one_or_none() or 0) + 1
    seg = TranscriptSegment(
        meeting_id=meeting_id,
        sequence_no=next_seq,
        start_time=now,
        end_time=now,
        speaker_id=speaker_id,
        speaker_name=speaker,
        source_language=language_detected,
        language_detected=language_detected,
        provider_event_id=str(provider_event_id) if provider_event_id else None,
        source_text=text,
        translations={},
        target_language=meeting.target_language or "en",
        translated_text=None,
        translation_status="translating",
        translation_error=None,
        confidence=0.95,
        is_final=True,
    )
    db.add(seg)
    meeting.lifecycle_state = "TRANSCRIBING"
    if agent:
        agent.agent_status = "connected"
        agent.heartbeat_at = now
    await db.commit()
    await db.refresh(seg)

    from app.services.moderation_service import schedule_segment_moderation
    schedule_segment_moderation(
        meeting_id=meeting.id,
        segment_id=seg.id,
        sequence_no=next_seq,
        speaker_id=seg.speaker_id,
        speaker_name=speaker,
        text=text,
        language=language_detected,
    )

    bridge_res = await route_segment_for_participants(meeting, seg, db)

    await manager.broadcast_to_meeting(str(meeting_id), {
        "type": "transcript_segment",
        "meeting_id": str(meeting_id),
        "segment_id": str(seg.id),
        "id": str(seg.id),
        "sequence_no": next_seq,
        "speaker": speaker,
        "speaker_id": seg.speaker_id,
        "speaker_name": speaker,
        "original_text": text,
        "source_text": text,
        "original_language": language_detected,
        "source_language": language_detected,
        "language_detected": language_detected,
        "provider_event_id": seg.provider_event_id,
        "translated_text": seg.translated_text,
        "target_language": seg.target_language,
        "translations": seg.translations or {},
        "translation_status": seg.translation_status,
        "translation_error": seg.translation_error,
        "translation_latency_ms": seg.translation_latency_ms,
        "tts_latency_ms": seg.tts_latency_ms,
        "audio_languages": seg.audio_languages or [],
        "confidence": 0.95,
        "timestamp": now.isoformat(),
        "start_time": now.isoformat(),
        "end_time": now.isoformat(),
        "is_final": True,
    })
    import asyncio
    asyncio.create_task(_maybe_broadcast_suggestions(meeting_id))
    return {"ok": True, "sequence_no": next_seq, "translation_status": seg.translation_status, "audio_languages": bridge_res.get("audio_languages", [])}


@meeting_router.post("/{meeting_id}/end")
async def end_meeting(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.provider_service import leave_recall_bot

    result = await db.execute(
        select(Meeting).where(Meeting.id == meeting_id, Meeting.host_user_id == current_user.id)
    )
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    meeting.lifecycle_state = "FINALIZING"
    await db.commit()

    agent_res = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting_id))
    agent = agent_res.scalar_one_or_none()
    if agent and agent.provider_bot_id:
        await leave_recall_bot(agent.provider_bot_id)
    if agent:
        agent.agent_status = "ended"

    task_key = str(meeting_id)
    if task_key in _agent_tasks and not _agent_tasks[task_key].done():
        _agent_tasks[task_key].cancel()

    meeting.status = "ended"
    meeting.lifecycle_state = "COMPLETED"
    meeting.end_time = datetime.utcnow()

    # Reconcile any final transcript segments from Recall.ai before marking finalized
    if meeting.provider != "mock" and agent and agent.provider_bot_id:
        from app.services.provider_service import fetch_recall_final_transcript
        from sqlalchemy import func
        final_utts = await fetch_recall_final_transcript(agent.provider_bot_id)
        if final_utts:
            seq_res = await db.execute(
                select(func.max(TranscriptSegment.sequence_no)).where(TranscriptSegment.meeting_id == meeting_id)
            )
            next_seq = (seq_res.scalar_one_or_none() or 0) + 1
            for idx, utt in enumerate(final_utts):
                words = utt.get("words") or []
                u_text = " ".join(w.get("text", "") for w in words).strip() or (utt.get("text") or "").strip()
                if not u_text:
                    continue
                part = utt.get("participant") or {}
                u_speaker = (part.get("name") or utt.get("speaker") or "Unknown speaker").strip()
                u_spk_id = str(part.get("id") or f"recall-{u_speaker.lower().replace(' ', '-')[:16]}")
                ev_id = str(utt.get("id") or f"final-{agent.provider_bot_id}-{idx}")
                dup = await db.execute(
                    select(TranscriptSegment.id).where(
                        TranscriptSegment.meeting_id == meeting_id,
                        TranscriptSegment.provider_event_id == ev_id,
                    )
                )
                if dup.scalar_one_or_none():
                    continue
                db.add(TranscriptSegment(
                    meeting_id=meeting_id,
                    sequence_no=next_seq,
                    start_time=datetime.utcnow(),
                    end_time=datetime.utcnow(),
                    speaker_id=u_spk_id,
                    speaker_name=u_speaker,
                    source_language=meeting.transcription_language if meeting.transcription_language != "auto" else "en",
                    provider_event_id=ev_id,
                    source_text=u_text,
                    translations={},
                    target_language=meeting.target_language or "en",
                    translation_status="completed",
                    confidence=0.95,
                    is_final=True,
                ))
                next_seq += 1

    meeting.transcript_finalized = True
    await db.commit()
    return {"status": "ended", "lifecycle_state": meeting.lifecycle_state, "transcript_finalized": True}


@meeting_router.get("/{meeting_id}/status")
async def get_meeting_status(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.provider_service import get_recall_bot_status, map_recall_status_to_lifecycle

    result = await db.execute(
        select(Meeting).where(Meeting.id == meeting_id, Meeting.host_user_id == current_user.id)
    )
    meeting = result.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    agent_result = await db.execute(select(AgentSession).where(AgentSession.meeting_id == meeting_id))
    agent = agent_result.scalar_one_or_none()

    # Live Recall.ai poll fallback when bot is active
    if agent and agent.provider_bot_id and meeting.lifecycle_state not in ("COMPLETED", "FAILED", "LEFT"):
        bot_data = await get_recall_bot_status(agent.provider_bot_id)
        if bot_data and bot_data.get("status_changes"):
            latest = bot_data["status_changes"][-1]
            code = latest.get("code", "")
            lifecycle = map_recall_status_to_lifecycle(code)
            meeting.lifecycle_state = lifecycle
            if lifecycle in ("JOINED", "CAPTURING_AUDIO", "TRANSCRIBING"):
                agent.agent_status = "connected"
                agent.heartbeat_at = datetime.utcnow()
            elif lifecycle == "FAILED":
                meeting.status = "failed"
                meeting.failure_reason = f"Bot failed: {code}"
                agent.agent_status = "disconnected"
            await db.commit()

    from app.services.participant_service import get_meeting_participants_summary
    part_summary = await get_meeting_participants_summary(meeting_id, db)

    return {
        "meeting_status": meeting.status,
        "lifecycle_state": meeting.lifecycle_state,
        "failure_reason": meeting.failure_reason,
        "agent_status": agent.agent_status if agent else "unknown",
        "provider_bot_id": agent.provider_bot_id if agent else None,
        "last_error": agent.last_error if agent else None,
        "heartbeat_at": agent.heartbeat_at.isoformat() if agent and agent.heartbeat_at else None,
        "capture_gap": agent.capture_gap if agent else False,
        **part_summary,
    }


@meeting_router.get("/{meeting_id}/participants")
async def get_meeting_participants(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.participant_service import get_meeting_participants_summary
    await MeetingService.get_meeting(meeting_id, current_user.id, db)
    return await get_meeting_participants_summary(meeting_id, db)


# ============================================================
# TRANSCRIPT ROUTER
# ============================================================
transcript_router = APIRouter(prefix="/api/meetings", tags=["transcript"])


@transcript_router.get("/{meeting_id}/transcript", response_model=List[TranscriptSegmentOut])
async def get_transcript(
    meeting_id: uuid.UUID,
    after_sequence: Optional[int] = None,
    limit: int = 500,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    m_res = await db.execute(
        select(Meeting).where(Meeting.id == meeting_id, Meeting.host_user_id == current_user.id)
    )
    if not m_res.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Meeting not found")

    query = select(TranscriptSegment).where(TranscriptSegment.meeting_id == meeting_id)
    if after_sequence is not None:
        query = query.where(TranscriptSegment.sequence_no > after_sequence)
    query = query.order_by(TranscriptSegment.sequence_no).limit(limit)
    result = await db.execute(query)
    return list(result.scalars().all())


@transcript_router.get("/{meeting_id}/transcript/export")
async def export_transcript(
    meeting_id: uuid.UUID,
    format: str = "txt",
    language: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.translation_service import normalize_lang_code, translate_segment_text

    m_res = await db.execute(
        select(Meeting).where(Meeting.id == meeting_id, Meeting.host_user_id == current_user.id)
    )
    meeting = m_res.scalar_one_or_none()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    if meeting.status == "active" and meeting.lifecycle_state == "FINALIZING":
        raise HTTPException(status_code=409, detail="Transcript finalization is still processing. Please retry shortly.")

    res = await db.execute(
        select(TranscriptSegment)
        .where(TranscriptSegment.meeting_id == meeting_id, TranscriptSegment.is_final == True)
        .order_by(TranscriptSegment.sequence_no, TranscriptSegment.start_time)
    )
    segments = list(res.scalars().all())

    req_lang = normalize_lang_code(language) if language else None
    src_lang = meeting.source_language or (segments[0].source_language if segments else "auto")
    selected_lang = req_lang or meeting.target_language or src_lang

    date_str = meeting.created_at.strftime("%Y-%m-%d %H:%M UTC") if meeting.created_at else "Unknown"
    dur_str = "In progress"
    if meeting.start_time and meeting.end_time:
        secs = max(0, int((meeting.end_time - meeting.start_time).total_seconds()))
        dur_str = f"{secs // 60}m {secs % 60}s"

    lines = [
        "NEXMEET — MEETING TRANSCRIPT",
        "",
        f"Meeting: {meeting.title}",
        f"Date: {date_str}",
        f"Duration: {dur_str}",
        f"Source Language: {src_lang}",
        f"Selected Language: {selected_lang}",
        "",
    ]

    changed = False
    for s in segments:
        ts = s.start_time.strftime("%H:%M:%S") if s.start_time else "00:00:00"
        speaker = s.speaker_name or "Unknown speaker"
        s_src = normalize_lang_code(s.source_language)
        out_text = s.source_text

        if req_lang and req_lang != s_src:
            cached_tr = (s.translations or {}).get(req_lang)
            if cached_tr:
                out_text = cached_tr
            else:
                tr = await translate_segment_text(s.source_text, s_src, req_lang)
                if tr.get("translation_status") == "completed" and tr.get("translated_text"):
                    out_text = tr["translated_text"]
                    tr_map = dict(s.translations or {})
                    tr_map[req_lang] = out_text
                    s.translations = tr_map
                    changed = True
                else:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Unable to translate segment #{s.sequence_no} into '{req_lang}' for export.",
                    )

        lines.append(f"[{ts}] {speaker}:")
        lines.append(out_text)
        lines.append("")

    if changed:
        await db.commit()

    content = "\n".join(lines)
    ext = "md" if format == "md" else "txt"
    return Response(
        content=content.encode("utf-8"),
        media_type="text/plain; charset=utf-8" if ext == "txt" else "text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="nexmeet-transcript-{meeting_id}.{ext}"'},
    )


# ============================================================
# CHAT ROUTER
# ============================================================
chat_router = APIRouter(prefix="/api/meetings", tags=["chat"])


async def _build_authorized_historical_context(
    user_id: uuid.UUID,
    current_meeting_id: uuid.UUID,
    db: AsyncSession,
) -> str:
    prev_res = await db.execute(
        select(Meeting)
        .where(Meeting.host_user_id == user_id, Meeting.id != current_meeting_id)
        .order_by(desc(Meeting.created_at))
        .limit(3)
    )
    prev_meetings = list(prev_res.scalars().all())
    if not prev_meetings:
        return ""

    blocks = []
    for m in prev_meetings:
        mom_res = await db.execute(select(MoM).where(MoM.meeting_id == m.id))
        mom = mom_res.scalar_one_or_none()
        if mom and mom.summary:
            blocks.append(f"Meeting '{m.title}' ({m.created_at.strftime('%Y-%m-%d')}): {mom.summary}")
        else:
            seg_res = await db.execute(
                select(TranscriptSegment)
                .where(TranscriptSegment.meeting_id == m.id)
                .order_by(desc(TranscriptSegment.sequence_no))
                .limit(5)
            )
            segs = list(reversed(seg_res.scalars().all()))
            if segs:
                snippet = " | ".join(f"{s.speaker_name}: {s.source_text}" for s in segs)
                blocks.append(f"Meeting '{m.title}' ({m.created_at.strftime('%Y-%m-%d')}): {snippet}")
    return "\n".join(blocks)


@chat_router.get("/{meeting_id}/chat", response_model=List[ChatMessageOut])
async def get_chat_history(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await MeetingService.get_meeting(meeting_id, current_user.id, db)
    res = await db.execute(
        select(MeetingChatMessage)
        .where(
            MeetingChatMessage.meeting_id == meeting_id,
            MeetingChatMessage.user_id == current_user.id,
        )
        .order_by(MeetingChatMessage.created_at)
    )
    return list(res.scalars().all())


@chat_router.delete("/{meeting_id}/chat")
async def clear_chat_history(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import delete
    await MeetingService.get_meeting(meeting_id, current_user.id, db)
    await db.execute(
        delete(MeetingChatMessage).where(
            MeetingChatMessage.meeting_id == meeting_id,
            MeetingChatMessage.user_id == current_user.id,
        )
    )
    await db.commit()
    return {"cleared": True}


async def _bg_sync_recording(meeting_id: uuid.UUID) -> None:
    try:
        from app.database import AsyncSessionLocal
        from app.services.recording_service import sync_recording_from_recall
        async with AsyncSessionLocal() as db:
            m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
            meeting = m_res.scalar_one_or_none()
            if meeting:
                await sync_recording_from_recall(meeting, db)
    except Exception as e:
        logger.error(f"Background recording sync error: {e}")


async def _maybe_broadcast_suggestions(meeting_id: uuid.UUID) -> None:
    try:
        from app.database import AsyncSessionLocal
        from app.websocket.manager import manager
        async with AsyncSessionLocal() as db:
            res = await db.execute(
                select(TranscriptSegment)
                .where(TranscriptSegment.meeting_id == meeting_id, TranscriptSegment.is_final == True)
                .order_by(TranscriptSegment.sequence_no)
            )
            segs = list(res.scalars().all())
            if not should_refresh_suggestions(str(meeting_id), len(segs)):
                return
            m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
            meeting = m_res.scalar_one_or_none()
            resp_lang = meeting.target_language if meeting else "en"
            seg_dicts = [
                {
                    "id": str(s.id),
                    "sequence_no": s.sequence_no,
                    "speaker_name": s.speaker_name,
                    "source_text": s.source_text,
                    "start_time": s.start_time.isoformat() if s.start_time else "",
                }
                for s in segs
            ]
        sug = await generate_dynamic_suggestions(str(meeting_id), seg_dicts, response_language=resp_lang)
        if sug.get("suggestions"):
            await manager.broadcast_to_meeting(str(meeting_id), {
                "type": "suggestions_updated",
                "meeting_id": str(meeting_id),
                "suggestions": sug["suggestions"],
                "updated_at": sug.get("updated_at"),
                "segment_count": sug.get("segment_count", len(seg_dicts)),
            })
    except Exception as e:
        logger.error(f"Background suggestions broadcast error: {e}")


@chat_router.get(
    "/{meeting_id}/suggestions",
    response_model=DynamicSuggestionsOut,
    dependencies=[Depends(rate_limit_dependency("ai_suggestions", "RATE_LIMIT_AI_COPILOT", tier="ai", key_by="user"))],
)
async def get_dynamic_suggestions(
    meeting_id: uuid.UUID,
    force: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meeting = await MeetingService.get_meeting(meeting_id, current_user.id, db)
    res = await db.execute(
        select(TranscriptSegment)
        .where(TranscriptSegment.meeting_id == meeting_id, TranscriptSegment.is_final == True)
        .order_by(TranscriptSegment.sequence_no)
    )
    segs = list(res.scalars().all())
    seg_dicts = [
        {
            "id": str(s.id),
            "sequence_no": s.sequence_no,
            "speaker_name": s.speaker_name,
            "source_text": s.source_text,
            "start_time": s.start_time.isoformat() if s.start_time else "",
        }
        for s in segs
    ]
    pref_res = await db.execute(
        select(MeetingParticipantPreference).where(
            MeetingParticipantPreference.meeting_id == meeting_id,
            MeetingParticipantPreference.user_id == current_user.id,
        )
    )
    pref = pref_res.scalar_one_or_none()
    resp_lang = (pref.caption_language if pref else None) or current_user.preferred_language or meeting.target_language or "en"
    return await generate_dynamic_suggestions(str(meeting_id), seg_dicts, response_language=resp_lang, force=force)


@chat_router.get("/{meeting_id}/my-tasks")
async def get_my_assigned_tasks(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meeting = await MeetingService.get_meeting(meeting_id, current_user.id, db)
    seg_res = await db.execute(
        select(TranscriptSegment)
        .where(TranscriptSegment.meeting_id == meeting_id, TranscriptSegment.is_final == True)
        .order_by(TranscriptSegment.sequence_no)
    )
    segs = list(seg_res.scalars().all())
    seg_dicts = [
        {
            "id": str(s.id),
            "sequence_no": s.sequence_no,
            "speaker_name": s.speaker_name,
            "source_text": s.source_text,
            "start_time": s.start_time.isoformat() if s.start_time else "",
        }
        for s in segs
    ]
    ai_res = await db.execute(
        select(ActionItem).where(ActionItem.meeting_id == meeting_id).order_by(ActionItem.created_at)
    )
    action_dicts = [
        {
            "id": str(a.id),
            "title": a.title,
            "owner": a.owner,
            "due_date": a.due_date,
            "status": a.status,
        }
        for a in ai_res.scalars().all()
    ]
    return await get_tasks_assigned_to_user(
        current_user.name,
        current_user.email,
        seg_dicts,
        action_dicts,
        response_language=current_user.preferred_language or meeting.target_language,
    )


@chat_router.post(
    "/{meeting_id}/chat",
    response_model=ChatResponse,
    dependencies=[Depends(rate_limit_dependency("ai_copilot", "RATE_LIMIT_AI_COPILOT", tier="ai", key_by="user"))],
)
async def chat(
    meeting_id: uuid.UUID,
    data: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    meeting = await MeetingService.get_meeting(meeting_id, current_user.id, db)

    result = await db.execute(
        select(TranscriptSegment)
        .where(TranscriptSegment.meeting_id == meeting_id)
        .order_by(desc(TranscriptSegment.sequence_no))
        .limit(150)
    )
    segments = list(result.scalars().all())
    from app.models import MeetingRecording
    rec_res = await db.execute(select(MeetingRecording).where(MeetingRecording.meeting_id == meeting_id))
    rec_obj = rec_res.scalar_one_or_none()
    ordered_segs = list(reversed(segments))
    base_time = (rec_obj.started_at if rec_obj else None) or (ordered_segs[0].start_time if ordered_segs else None)
    seg_dicts = [
        {
            "id": str(s.id),
            "sequence_no": s.sequence_no,
            "speaker_name": s.speaker_name,
            "source_text": s.source_text,
            "start_time": s.start_time.isoformat() if s.start_time else "",
            "offset_seconds": max(0, int((s.start_time - base_time).total_seconds())) if (base_time and s.start_time) else 0,
        }
        for s in ordered_segs
    ]

    hist_res = await db.execute(
        select(MeetingChatMessage)
        .where(
            MeetingChatMessage.meeting_id == meeting_id,
            MeetingChatMessage.user_id == current_user.id,
        )
        .order_by(desc(MeetingChatMessage.created_at))
        .limit(10)
    )
    history = [
        {"role": m.role, "content": m.content}
        for m in reversed(list(hist_res.scalars().all()))
    ]

    historical_context = await _build_authorized_historical_context(current_user.id, meeting_id, db)

    pref_res = await db.execute(
        select(MeetingParticipantPreference).where(
            MeetingParticipantPreference.meeting_id == meeting_id,
            MeetingParticipantPreference.user_id == current_user.id,
        )
    )
    pref = pref_res.scalar_one_or_none()
    resp_lang = (pref.caption_language if pref else None) or current_user.preferred_language or meeting.target_language or "en"

    ai_res = await db.execute(
        select(ActionItem).where(ActionItem.meeting_id == meeting_id).order_by(ActionItem.created_at)
    )
    action_dicts = [
        {"title": a.title, "owner": a.owner, "due_date": a.due_date, "status": a.status}
        for a in ai_res.scalars().all()
    ]

    from app.services.task_flowchart_service import handle_chatbot_task_command
    task_cmd_response = await handle_chatbot_task_command(
        question=data.question,
        user=current_user,
        meeting_id=meeting_id,
        db=db,
    )
    if task_cmd_response is not None:
        response = task_cmd_response
    else:
        response = await ask_ai_chat(
            data.question,
            seg_dicts,
            history=history,
            historical_context=historical_context,
            meeting_title=meeting.title,
            response_language=resp_lang,
            user_identity=f"{current_user.name} ({current_user.email})",
            stored_action_items=action_dicts,
            mode=data.mode,
        )

    user_msg = MeetingChatMessage(
        meeting_id=meeting_id,
        user_id=current_user.id,
        role="user",
        content=data.question,
        has_context=True,
        source_segments=[],
    )
    assistant_msg = MeetingChatMessage(
        meeting_id=meeting_id,
        user_id=current_user.id,
        role="assistant",
        content=response["answer"],
        has_context=response.get("has_context", False),
        source_segments=response.get("source_segments", []),
        error_message=response.get("error"),
    )
    db.add(user_msg)
    db.add(assistant_msg)
    await db.commit()
    await db.refresh(assistant_msg)

    response["message_id"] = str(assistant_msg.id)
    return response


# ============================================================
# MOM ROUTER
# ============================================================
mom_router = APIRouter(prefix="/api/meetings", tags=["mom"])


@mom_router.post(
    "/{meeting_id}/mom/generate",
    response_model=MoMOut,
    dependencies=[Depends(rate_limit_dependency("ai_mom_generate", "RATE_LIMIT_AI_SUMMARY_MOM", tier="ai", key_by="user"))],
)
async def generate_meeting_mom(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(TranscriptSegment)
        .where(TranscriptSegment.meeting_id == meeting_id)
        .order_by(TranscriptSegment.sequence_no)
    )
    segments = list(result.scalars().all())
    seg_dicts = [
        {"speaker_name": s.speaker_name, "source_text": s.source_text,
         "start_time": s.start_time.isoformat() if s.start_time else ""}
        for s in segments
    ]
    mom_data = await generate_mom(seg_dicts)

    # Save or update MoM
    existing = await db.execute(select(MoM).where(MoM.meeting_id == meeting_id))
    mom = existing.scalar_one_or_none()
    if mom:
        mom.summary = mom_data.get("summary", "")
        mom.topics = mom_data.get("topics", [])
        mom.decisions = mom_data.get("decisions", [])
        mom.action_items = mom_data.get("action_items", [])
    else:
        mom = MoM(
            meeting_id=meeting_id,
            summary=mom_data.get("summary", ""),
            topics=mom_data.get("topics", []),
            decisions=mom_data.get("decisions", []),
            action_items=mom_data.get("action_items", []),
        )
        db.add(mom)

    # Also create individual action items
    for item in mom_data.get("action_items", []):
        ai = ActionItem(
            meeting_id=meeting_id,
            title=item.get("title", ""),
            owner=item.get("owner"),
            due_date=item.get("due_date"),
            status="open",
        )
        db.add(ai)

    await db.commit()
    await db.refresh(mom)
    return mom


@mom_router.get("/{meeting_id}/mom", response_model=MoMOut)
async def get_mom(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(MoM).where(MoM.meeting_id == meeting_id))
    mom = result.scalar_one_or_none()
    if not mom:
        raise HTTPException(status_code=404, detail="MoM not generated yet")
    return mom


@mom_router.patch("/{meeting_id}/mom", response_model=MoMOut)
async def update_mom(
    meeting_id: uuid.UUID,
    data: MoMUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(MoM).where(MoM.meeting_id == meeting_id))
    mom = result.scalar_one_or_none()
    if not mom:
        raise HTTPException(status_code=404, detail="MoM not found")

    for field, value in data.model_dump(exclude_none=True).items():
        setattr(mom, field, value)
    await db.commit()
    await db.refresh(mom)
    return mom


# ============================================================
# ACTION ITEMS ROUTER
# ============================================================
action_router = APIRouter(prefix="/api", tags=["actions"])


@action_router.get("/meetings/{meeting_id}/action-items", response_model=List[ActionItemOut])
async def list_action_items(
    meeting_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(ActionItem).where(ActionItem.meeting_id == meeting_id).order_by(ActionItem.created_at)
    )
    return list(result.scalars().all())


@action_router.get("/tasks/my-flowchart")
async def get_my_task_flowchart(
    meeting_id: Optional[uuid.UUID] = None,
    filter: str = "all",
    last_meeting: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.task_flowchart_service import get_user_task_flowchart
    return await get_user_task_flowchart(
        user=current_user,
        db=db,
        meeting_id=meeting_id,
        status_filter=filter,
        last_meeting_only=last_meeting,
    )


@action_router.patch("/action-items/{item_id}", response_model=ActionItemOut)
async def update_action_item(
    item_id: uuid.UUID,
    data: ActionItemUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.task_flowchart_service import (
        VALID_TASK_STATUSES,
        is_user_authorized_for_task,
        normalize_task_status,
    )
    result = await db.execute(select(ActionItem).where(ActionItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Action item not found")

    m_res = await db.execute(select(Meeting).where(Meeting.id == item.meeting_id))
    meeting = m_res.scalar_one_or_none()
    if not is_user_authorized_for_task(item, meeting, current_user):
        raise HTTPException(status_code=403, detail="Not authorized to update this task")

    updates = data.model_dump(exclude_none=True)
    # Preserve original assignment/ownership unless explicitly changed by host/admin
    if "status" in updates:
        norm = normalize_task_status(updates["status"])
        if norm not in VALID_TASK_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid task status")
        item.status = norm
        item.completed_at = datetime.utcnow() if norm == "completed" else None
        del updates["status"]

    if "priority" in updates:
        p = str(updates["priority"]).lower()
        if p not in ("low", "medium", "high", "urgent"):
            raise HTTPException(status_code=400, detail="Invalid priority")
        item.priority = p
        del updates["priority"]

    for field, value in updates.items():
        if field in ("owner",) and item.owner and current_user.role != "admin" and (not meeting or meeting.host_user_id != current_user.id):
            continue
        setattr(item, field, value)

    await db.commit()
    await db.refresh(item)
    return item


@action_router.put("/action-items/{item_id}/notes")
async def upsert_task_personal_note(
    item_id: uuid.UUID,
    payload: dict,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.models import TaskPersonalNote
    from app.services.task_flowchart_service import is_user_authorized_for_task

    result = await db.execute(select(ActionItem).where(ActionItem.id == item_id))
    item = result.scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Action item not found")

    m_res = await db.execute(select(Meeting).where(Meeting.id == item.meeting_id))
    meeting = m_res.scalar_one_or_none()
    if not is_user_authorized_for_task(item, meeting, current_user):
        raise HTTPException(status_code=403, detail="Not authorized to access notes for this task")

    content = str(payload.get("content", ""))
    n_res = await db.execute(
        select(TaskPersonalNote).where(
            TaskPersonalNote.task_id == item_id,
            TaskPersonalNote.user_id == current_user.id,
        )
    )
    note_obj = n_res.scalar_one_or_none()
    if not note_obj:
        note_obj = TaskPersonalNote(task_id=item_id, user_id=current_user.id, content=content)
        db.add(note_obj)
    else:
        note_obj.content = content
        note_obj.updated_at = datetime.utcnow()

    await db.commit()
    await db.refresh(note_obj)
    return {
        "task_id": str(item_id),
        "content": note_obj.content,
        "updated_at": note_obj.updated_at.isoformat() if note_obj.updated_at else None,
    }


# ============================================================
# CATCH-UP ROUTER
# ============================================================
catchup_router = APIRouter(prefix="/api/meetings", tags=["catchup"])


@catchup_router.post(
    "/{meeting_id}/catch-up",
    response_model=CatchUpOut,
    dependencies=[Depends(rate_limit_dependency("ai_catchup", "RATE_LIMIT_AI_SUMMARY_MOM", tier="ai", key_by="user"))],
)
async def request_catchup(
    meeting_id: uuid.UUID,
    data: CatchUpRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.websocket.reconnect import build_catchup
    if data.to_sequence is None:
        result = await db.execute(
            select(TranscriptSegment.sequence_no)
            .where(TranscriptSegment.meeting_id == meeting_id)
            .order_by(desc(TranscriptSegment.sequence_no))
            .limit(1)
        )
        to_seq = result.scalar_one_or_none() or data.from_sequence
    else:
        to_seq = data.to_sequence

    return await build_catchup(meeting_id, current_user.id, data.from_sequence, to_seq, db)
