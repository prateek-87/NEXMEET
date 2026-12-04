"""
Participant-level Language Bridge Router.
Groups active participants by distinct target language so each target language is translated
and synthesized at most once per transcript segment, then routed per-participant over WebSocket.
"""
from datetime import datetime
import time
from typing import Any, Dict, List
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Meeting, MeetingParticipantPreference, TranscriptSegment, User
from app.services.elevenlabs_service import synthesize_translated_audio
from app.services.translation_service import normalize_lang_code, translate_segment_text
from app.utils.logger import get_logger
from app.websocket.manager import manager

logger = get_logger(__name__)


async def get_or_create_participant_preference(
    meeting_id: uuid.UUID,
    user_id: uuid.UUID,
    db: AsyncSession,
) -> MeetingParticipantPreference:
    res = await db.execute(
        select(MeetingParticipantPreference).where(
            MeetingParticipantPreference.meeting_id == meeting_id,
            MeetingParticipantPreference.user_id == user_id,
        )
    )
    pref = res.scalar_one_or_none()
    if pref:
        return pref

    user_res = await db.execute(select(User).where(User.id == user_id))
    user = user_res.scalar_one_or_none()
    m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = m_res.scalar_one_or_none()
    default_lang = normalize_lang_code(
        (user.preferred_language if user else None)
        or (meeting.target_language if meeting else None)
        or "en"
    )

    pref = MeetingParticipantPreference(
        meeting_id=meeting_id,
        user_id=user_id,
        audio_language=default_lang,
        caption_language=default_lang,
        audio_mode="translated_captions",
        original_audio_enabled=False,
        translated_audio_enabled=True,
        is_muted=False,
        captions_visible=True,
    )
    db.add(pref)
    await db.commit()
    await db.refresh(pref)
    return pref


async def route_segment_for_participants(
    meeting: Meeting,
    seg: TranscriptSegment,
    db: AsyncSession,
) -> Dict[str, Any]:
    """
    Translate & synthesize a finalized segment once per distinct participant target language,
    store translations + latencies on the segment, and emit per-user WebSocket events.
    """
    meeting_id_str = str(meeting.id)
    src_lang = normalize_lang_code(seg.source_language)
    now_iso = datetime.utcnow().isoformat()

    # Collect all participant preferences (stored + active WS users + host)
    pref_res = await db.execute(
        select(MeetingParticipantPreference).where(MeetingParticipantPreference.meeting_id == meeting.id)
    )
    prefs: List[MeetingParticipantPreference] = list(pref_res.scalars().all())
    pref_by_user: Dict[str, MeetingParticipantPreference] = {str(p.user_id): p for p in prefs}

    active_ws_users = set(manager.get_meeting_user_ids(meeting_id_str))
    active_ws_users.add(str(meeting.host_user_id))
    for uid in active_ws_users:
        if uid not in pref_by_user:
            pref = await get_or_create_participant_preference(meeting.id, uuid.UUID(uid), db)
            pref_by_user[uid] = pref

    # Group distinct target languages needed for captions and audio
    needed_caption_langs = {normalize_lang_code(p.caption_language) for p in pref_by_user.values()}
    needed_audio_langs = {
        normalize_lang_code(p.audio_language)
        for p in pref_by_user.values()
        if p.translated_audio_enabled and not p.is_muted and p.audio_mode in ("translated", "translated_captions")
    }
    if meeting.target_language:
        needed_caption_langs.add(normalize_lang_code(meeting.target_language))

    all_target_langs = needed_caption_langs | needed_audio_langs

    translations_map: Dict[str, str] = dict(seg.translations or {})
    lang_results: Dict[str, Dict[str, Any]] = {}
    audio_ready_langs: List[str] = list(seg.audio_languages or [])
    max_tr_latency = seg.translation_latency_ms or 0
    max_tts_latency = seg.tts_latency_ms or 0

    for tgt_lang in sorted(all_target_langs):
        await manager.broadcast_to_meeting(meeting_id_str, {
            "type": "translation_started",
            "meeting_id": meeting_id_str,
            "segment_id": str(seg.id),
            "speaker_id": seg.speaker_id,
            "source_language": src_lang,
            "target_language": tgt_lang,
            "timestamp": now_iso,
            "status": "translating",
        })

        t0 = time.perf_counter()
        tr = await translate_segment_text(seg.source_text, src_lang, tgt_lang)
        tr_latency_ms = int((time.perf_counter() - t0) * 1000)
        max_tr_latency = max(max_tr_latency, tr_latency_ms)

        if tr["translation_status"] == "completed" and tr["translated_text"]:
            translations_map[tgt_lang] = tr["translated_text"]
            lang_results[tgt_lang] = {**tr, "latency_ms": tr_latency_ms}
            await manager.broadcast_to_meeting(meeting_id_str, {
                "type": "translation_completed",
                "meeting_id": meeting_id_str,
                "segment_id": str(seg.id),
                "speaker_id": seg.speaker_id,
                "source_language": src_lang,
                "target_language": tgt_lang,
                "translated_text": tr["translated_text"],
                "latency_ms": tr_latency_ms,
                "timestamp": datetime.utcnow().isoformat(),
                "status": "completed",
            })
        else:
            lang_results[tgt_lang] = {**tr, "latency_ms": tr_latency_ms}
            await manager.broadcast_to_meeting(meeting_id_str, {
                "type": "translation_failed",
                "meeting_id": meeting_id_str,
                "segment_id": str(seg.id),
                "speaker_id": seg.speaker_id,
                "source_language": src_lang,
                "target_language": tgt_lang,
                "error": tr.get("error"),
                "latency_ms": tr_latency_ms,
                "timestamp": datetime.utcnow().isoformat(),
                "status": "failed",
            })

    # Synthesize TTS once per distinct needed audio language (including same-language playback when requested)
    audio_results: Dict[str, Dict[str, Any]] = {}
    for aud_lang in sorted(needed_audio_langs):
        tr_res = lang_results.get(aud_lang)
        tts_text = seg.source_text if aud_lang == src_lang else (tr_res.get("translated_text") if tr_res else None)
        if not tts_text or (aud_lang != src_lang and (not tr_res or tr_res.get("translation_status") != "completed")):
            continue
        tts_res = await synthesize_translated_audio(
            text=tts_text,
            target_lang=aud_lang,
            segment_id=str(seg.id),
            meeting_id=meeting_id_str,
        )
        audio_results[aud_lang] = tts_res
        if tts_res.get("ok"):
            if aud_lang not in audio_ready_langs:
                audio_ready_langs.append(aud_lang)
            max_tts_latency = max(max_tts_latency, int(tts_res.get("latency_ms") or 0))

    # Persist segment updates
    default_tgt = normalize_lang_code(meeting.target_language or "en")
    default_tr = lang_results.get(default_tgt, {})
    seg.translations = translations_map
    seg.target_language = default_tgt
    seg.translated_text = translations_map.get(default_tgt)
    if default_tr:
        seg.translation_status = default_tr.get("translation_status", seg.translation_status)
        seg.translation_error = default_tr.get("error")
    seg.translation_latency_ms = max_tr_latency
    seg.tts_latency_ms = max_tts_latency if max_tts_latency > 0 else None
    seg.audio_languages = audio_ready_langs
    await db.commit()
    await db.refresh(seg)

    # Deliver personalized caption + audio events per authorized participant
    for uid, pref in pref_by_user.items():
        cap_lang = normalize_lang_code(pref.caption_language)
        aud_lang = normalize_lang_code(pref.audio_language)
        cap_res = lang_results.get(cap_lang, {})

        if pref.captions_visible:
            await manager.send_to_user_in_meeting(meeting_id_str, uid, {
                "type": "translated_caption_received",
                "meeting_id": meeting_id_str,
                "participant_id": uid,
                "speaker_id": seg.speaker_id,
                "speaker_name": seg.speaker_name,
                "segment_id": str(seg.id),
                "sequence_no": seg.sequence_no,
                "source_language": src_lang,
                "target_language": cap_lang,
                "original_text": seg.source_text,
                "translated_text": translations_map.get(cap_lang),
                "translations": translations_map,
                "translation_status": cap_res.get("translation_status", "completed" if cap_lang == src_lang else "failed"),
                "translation_error": cap_res.get("error"),
                "latency_ms": cap_res.get("latency_ms", 0),
                "timestamp": now_iso,
                "status": cap_res.get("translation_status", "completed"),
            })

        if (
            pref.translated_audio_enabled
            and not pref.is_muted
            and pref.audio_mode in ("translated", "translated_captions")
            and aud_lang != src_lang
        ):
            aud_res = audio_results.get(aud_lang)
            if aud_res and aud_res.get("ok"):
                tr_lat = (lang_results.get(aud_lang) or {}).get("latency_ms", 0)
                tts_lat = aud_res.get("latency_ms", 0)
                await manager.send_to_user_in_meeting(meeting_id_str, uid, {
                    "type": "translated_audio_ready",
                    "meeting_id": meeting_id_str,
                    "participant_id": uid,
                    "speaker_id": seg.speaker_id,
                    "speaker_name": seg.speaker_name,
                    "segment_id": str(seg.id),
                    "sequence_no": seg.sequence_no,
                    "source_language": src_lang,
                    "target_language": aud_lang,
                    "audio_url": aud_res["audio_url"],
                    "translation_latency_ms": tr_lat,
                    "tts_latency_ms": tts_lat,
                    "total_latency_ms": tr_lat + tts_lat,
                    "timestamp": datetime.utcnow().isoformat(),
                    "status": "ready",
                })

    return {
        "translations": translations_map,
        "audio_languages": audio_ready_langs,
        "translation_latency_ms": max_tr_latency,
        "tts_latency_ms": max_tts_latency,
    }
