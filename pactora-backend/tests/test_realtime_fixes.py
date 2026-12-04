import asyncio
from datetime import datetime, timedelta
import os
import sys
import time
import uuid
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import AsyncSessionLocal, create_tables
from app.main import app
from app.models import Meeting, MeetingParticipantPreference, TranscriptSegment, User
from app.services.elevenlabs_service import synthesize_translated_audio
from app.services.language_bridge_service import route_segment_for_participants
from app.services.participant_service import get_meeting_participants_summary, upsert_participant_event
from app.services.provider_service import _dispatch_recall_bot, validate_stt_language_support
from app.services.rate_limiter import set_redis_client_for_testing
from app.utils.security import create_access_token, get_password_hash


class SharedTestRedis:
    def __init__(self):
        self._data = {}

    async def ping(self):
        return True

    async def eval(self, script, numkeys, key, window_ms):
        now_ms = int(time.time() * 1000)
        entry = self._data.get(key)
        if not entry or entry[1] <= now_ms:
            count = 1
            exp_ms = now_ms + int(window_ms)
        else:
            count = entry[0] + 1
            exp_ms = entry[1]
        self._data[key] = (count, exp_ms)
        return [count, max(1, exp_ms - now_ms)]


def test_stt_language_validation_and_dispatch():
    res_gu = validate_stt_language_support("recallai_streaming", "gu")
    assert res_gu["supported"] is True and res_gu["language"] == "gu"

    res_dg = validate_stt_language_support("deepgram", "gu")
    assert res_dg["supported"] is False and "gu" in res_dg["reason"]

    async def _check_payload():
        captured = {}

        class _FakeResp:
            status_code = 201
            def json(self):
                return {"id": "bot_gu_1", "status_changes": []}

        class _FakeClient:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *a):
                return False
            async def post(self, url, headers=None, json=None, timeout=None):
                captured["payload"] = json
                return _FakeResp()

        with patch("app.services.provider_service.httpx.AsyncClient", return_value=_FakeClient()):
            res = await _dispatch_recall_bot("m1", "https://meet.google.com/abc-defg-hij", transcription_language="gu")
            assert res["mode"] == "recall"
            assert captured["payload"]["recording_config"]["transcript"]["provider"]["recallai_streaming"]["language_code"] == "gu"

    asyncio.run(_check_payload())


def test_participants_transcription_export_and_playback():
    async def _run():
        await create_tables()
        set_redis_client_for_testing(SharedTestRedis())

        try:
            async with AsyncSessionLocal() as db:
                host = User(
                    name="Host User",
                    email=f"rt_host_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="gu",
                )
                other = User(
                    name="Other User",
                    email=f"rt_other_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                )
                db.add_all([host, other])
                await db.commit()
                await db.refresh(host)
                await db.refresh(other)

                meeting = Meeting(
                    host_user_id=host.id,
                    title="Project Discussion",
                    provider="google_meet",
                    meeting_url="https://meet.google.com/rt-test-123",
                    source_language="gu",
                    transcription_language="gu",
                    target_language="gu",
                    consent_status="granted",
                    status="active",
                    start_time=datetime.utcnow() - timedelta(minutes=5),
                )
                db.add(meeting)
                await db.commit()
                await db.refresh(meeting)

                # 1. Participant tests: 4 humans + 1 bot + duplicate join + leave + rejoin
                await upsert_participant_event(meeting.id, "bot_1", "NAXMEET AI Participant", "join", db, is_bot=True)
                await upsert_participant_event(meeting.id, "p1", "Harsh", "join", db)
                s1 = await get_meeting_participants_summary(meeting.id, db)
                assert s1["human_count"] == 1 and s1["bot_present"] is True

                await upsert_participant_event(meeting.id, "p2", "Prateek Kumar", "join", db)
                await upsert_participant_event(meeting.id, "p3", "MSI Group", "join", db)
                await upsert_participant_event(meeting.id, "p4", "", "join", db)  # Anonymous handled gracefully
                # Duplicate join for p2 must remain idempotent
                await upsert_participant_event(meeting.id, "p2", "Prateek Kumar", "join", db)
                s4 = await get_meeting_participants_summary(meeting.id, db)
                assert s4["human_count"] == 4 and s4["bot_present"] is True

                await upsert_participant_event(meeting.id, "p3", "MSI Group", "leave", db)
                s3 = await get_meeting_participants_summary(meeting.id, db)
                assert s3["human_count"] == 3

                await upsert_participant_event(meeting.id, "p3", "MSI Group", "join", db)
                s4b = await get_meeting_participants_summary(meeting.id, db)
                assert s4b["human_count"] == 4

                # 2. Gujarati, Hindi & English segments + duplicate webhook + translation & TTS
                t0 = datetime(2026, 12, 4, 10, 0, 0)
                seg_gu = TranscriptSegment(
                    meeting_id=meeting.id,
                    sequence_no=1,
                    start_time=t0 + timedelta(seconds=5),
                    end_time=t0 + timedelta(seconds=10),
                    speaker_id="p1",
                    speaker_name="Harsh",
                    source_language="gu",
                    source_text="નમસ્તે, આજે આપણે પ્રોજેક્ટ વિશે ચર્ચા કરીશું.",
                    translations={"hi": "नमस्ते, आज हम प्रोजेक्ट के बारे में चर्चा करेंगे।"},
                    target_language="gu",
                    is_final=True,
                )
                seg_hi = TranscriptSegment(
                    meeting_id=meeting.id,
                    sequence_no=2,
                    start_time=t0 + timedelta(seconds=12),
                    end_time=t0 + timedelta(seconds=18),
                    speaker_id="p2",
                    speaker_name="Prateek Kumar",
                    source_language="hi",
                    source_text="हाँ, चलिए शुरू करते हैं।",
                    translations={"gu": "હા, ચાલો શરૂઆત કરીએ."},
                    target_language="hi",
                    is_final=True,
                )
                db.add_all([seg_gu, seg_hi])
                await db.commit()
                await db.refresh(seg_gu)
                await db.refresh(seg_hi)

                # Host wants Gujarati audio playback
                db.add(MeetingParticipantPreference(
                    meeting_id=meeting.id,
                    user_id=host.id,
                    audio_language="gu",
                    caption_language="gu",
                    audio_mode="translated_captions",
                    translated_audio_enabled=True,
                ))
                await db.commit()

                async def _fake_tr(text, src, tgt):
                    if src == tgt:
                        return {"translated_text": text, "translation_status": "completed", "error": None}
                    return {"translated_text": f"[{tgt}] {text}", "translation_status": "completed", "error": None}

                with (
                    patch("app.services.language_bridge_service.translate_segment_text", side_effect=_fake_tr),
                    patch("app.services.language_bridge_service.synthesize_translated_audio", new=AsyncMock(return_value={
                        "ok": True,
                        "audio_url": f"/api/meetings/{meeting.id}/segments/{seg_gu.id}/audio?lang=gu",
                        "latency_ms": 40,
                        "cached": False,
                        "error": None,
                    })) as mock_tts,
                ):
                    await route_segment_for_participants(meeting, seg_gu, db)
                    # Gujarati -> Gujarati still generates Gujarati TTS playback when requested!
                    assert mock_tts.await_count >= 1

                # TTS failure must return ok=False cleanly (never fake English audio as Gujarati)
                with patch("app.services.elevenlabs_service.settings.OPENAI_API_KEY", ""):
                    fail_tts = await synthesize_translated_audio("નમસ્તે", "gu", str(seg_gu.id), str(meeting.id))
                    assert fail_tts["ok"] is False

                host_id, other_id, meeting_id, seg_gu_id = host.id, other.id, meeting.id, seg_gu.id

            host_tok = create_access_token({"sub": str(host_id)})
            other_tok = create_access_token({"sub": str(other_id)})

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 3. Participants endpoint
                p_res = await client.get(
                    f"/api/meetings/{meeting_id}/participants",
                    headers={"Authorization": f"Bearer {host_tok}"},
                )
                assert p_res.status_code == 200
                assert p_res.json()["human_count"] == 4

                # 4. UTF-8 TXT Export (Gujarati + Hindi Unicode preserved, chronological order)
                exp_res = await client.get(
                    f"/api/meetings/{meeting_id}/transcript/export",
                    params={"format": "txt"},
                    headers={"Authorization": f"Bearer {host_tok}"},
                )
                assert exp_res.status_code == 200
                txt = exp_res.content.decode("utf-8")
                assert "NEXMEET — MEETING TRANSCRIPT" in txt
                assert "નમસ્તે, આજે આપણે પ્રોજેક્ટ વિશે ચર્ચા કરીશું." in txt
                assert "हाँ, चलिए शुरू करते हैं।" in txt
                assert txt.index("Harsh:") < txt.index("Prateek Kumar:")

                # Translated TXT export (?language=hi)
                exp_hi = await client.get(
                    f"/api/meetings/{meeting_id}/transcript/export",
                    params={"format": "txt", "language": "hi"},
                    headers={"Authorization": f"Bearer {host_tok}"},
                )
                assert exp_hi.status_code == 200
                assert "नमस्ते, आज हम प्रोजेक्ट के बारे में चर्चा करेंगे।" in exp_hi.content.decode("utf-8")

                # Unauthorized user cannot export another user's transcript
                exp_unauth = await client.get(
                    f"/api/meetings/{meeting_id}/transcript/export",
                    params={"format": "txt"},
                    headers={"Authorization": f"Bearer {other_tok}"},
                )
                assert exp_unauth.status_code == 404

                # End meeting finalizes transcript
                end_res = await client.post(
                    f"/api/meetings/{meeting_id}/end",
                    headers={"Authorization": f"Bearer {host_tok}"},
                )
                assert end_res.status_code == 200
                assert end_res.json()["transcript_finalized"] is True

        finally:
            set_redis_client_for_testing(None)

    asyncio.run(_run())


if __name__ == "__main__":
    test_stt_language_validation_and_dispatch()
    test_participants_transcription_export_and_playback()
    print("ALL REALTIME FIXES TESTS PASSED")
