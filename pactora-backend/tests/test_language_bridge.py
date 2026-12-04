import asyncio
import os
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings
from app.database import AsyncSessionLocal, create_tables
from app.main import app
from app.models import Meeting, User
from app.services.elevenlabs_service import ELEVENLABS_AUDIO_LANGUAGES, synthesize_translated_audio
from app.utils.security import create_access_token, get_password_hash


def test_real_elevenlabs_tts_and_cache():
    async def _run():
        assert settings.ELEVENLABS_TRANSLATION_ENABLED is True
        assert bool(settings.ELEVENLABS_API_KEY)
        seg_id = f"seg-{uuid.uuid4().hex[:8]}"
        meeting_id = str(uuid.uuid4())

        res_hi = await synthesize_translated_audio(
            "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।",
            "hi",
            seg_id,
            meeting_id,
        )
        assert res_hi["ok"] is True, f"ElevenLabs HI TTS failed: {res_hi}"
        assert res_hi["latency_ms"] > 0
        print(f"REAL_ELEVENLABS_TTS_HI_LATENCY_MS={res_hi['latency_ms']}")

        # Second call hits bounded in-memory cache (0ms, no duplicate API call)
        res_hi_cached = await synthesize_translated_audio(
            "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।",
            "hi",
            seg_id,
            meeting_id,
        )
        assert res_hi_cached["ok"] is True
        assert res_hi_cached["cached"] is True

        # Unsupported TTS language returns explicit error
        res_te = await synthesize_translated_audio("నమస్కారం", "te", seg_id, meeting_id)
        assert res_te["ok"] is False
        assert "not supported" in (res_te["error"] or "").lower()

    asyncio.run(_run())


def test_multi_participant_grouped_routing_and_audio_delivery():
    async def _run():
        await create_tables()
        orig_tr_provider = settings.TRANSLATION_PROVIDER
        orig_tr_key = settings.GOOGLE_TRANSLATE_API_KEY

        try:
            async with AsyncSessionLocal() as db:
                u_a = User(
                    name="Participant A",
                    email=f"pa_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="hi",
                )
                u_b = User(
                    name="Participant B",
                    email=f"pb_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="ta",
                )
                u_c = User(
                    name="Participant C",
                    email=f"pc_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                )
                u_d = User(
                    name="Participant D (also Hindi)",
                    email=f"pd_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="hi",
                )
                u_outsider = User(
                    name="Outsider",
                    email=f"out_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                )
                db.add_all([u_a, u_b, u_c, u_d, u_outsider])
                await db.commit()
                for u in (u_a, u_b, u_c, u_d, u_outsider):
                    await db.refresh(u)
                ids = [u.id for u in (u_a, u_b, u_c, u_d, u_outsider)]

            t_a, t_b, t_c, t_d, t_out = [create_access_token({"sub": str(i)}) for i in ids]

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # Create meeting hosted by Participant C (English)
                c_res = await client.post(
                    "/api/meetings",
                    headers={"Authorization": f"Bearer {t_c}"},
                    json={"meeting_url": "https://meet.google.com/abc-defg-hij", "title": "Bridge Test", "target_language": "en"},
                )
                assert c_res.status_code == 201
                meeting_id = c_res.json()["id"]

                # Supported languages endpoint
                langs_res = await client.get("/api/meetings/languages/supported")
                assert langs_res.status_code == 200
                assert set(ELEVENLABS_AUDIO_LANGUAGES.keys()).issubset(set(langs_res.json()["audio_languages"].keys()))

                # Each participant sets their independent language preference
                for tok, lang in [(t_a, "hi"), (t_b, "ta"), (t_c, "en"), (t_d, "hi")]:
                    p_res = await client.patch(
                        f"/api/meetings/{meeting_id}/preferences",
                        headers={"Authorization": f"Bearer {tok}"},
                        json={
                            "audio_language": lang,
                            "caption_language": lang,
                            "audio_mode": "translated_captions",
                            "translated_audio_enabled": True,
                            "is_muted": False,
                            "captions_visible": True,
                        },
                    )
                    assert p_res.status_code == 200
                    assert p_res.json()["audio_language"] == lang

                # Track translation calls to verify grouping (hi & ta called once each, not twice for hi!)
                settings.TRANSLATION_PROVIDER = "google"
                settings.GOOGLE_TRANSLATE_API_KEY = "test-google-key"
                translate_calls = []

                async def fake_translate(text, src, tgt):
                    translate_calls.append(tgt)
                    if tgt == "hi":
                        return {"translated_text": "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।", "target_language": "hi", "translation_status": "completed", "error": None}
                    if tgt == "ta":
                        return {"translated_text": "இந்த திட்டத்தை வெள்ளிக்கிழமைக்குள் முடிக்க வேண்டும்.", "target_language": "ta", "translation_status": "completed", "error": None}
                    return {"translated_text": text, "target_language": tgt, "translation_status": "completed", "error": None}

                with patch("app.services.language_bridge_service.translate_segment_text", side_effect=fake_translate):
                    ev_id = f"ev-{uuid.uuid4().hex[:8]}"
                    w_res = await client.post(
                        f"/api/meetings/{meeting_id}/webhooks/recall",
                        json={
                            "event": "transcript.data",
                            "data": {
                                "id": ev_id,
                                "data": {
                                    "language_code": "en-US",
                                    "words": [{"text": "We"}, {"text": "need"}, {"text": "to"}, {"text": "complete"}, {"text": "the"}, {"text": "project"}, {"text": "by"}, {"text": "Friday."}],
                                    "participant": {"id": "p-c", "name": "Participant C"},
                                },
                            },
                        },
                    )
                    assert w_res.status_code == 200
                    body = w_res.json()
                    assert set(body["audio_languages"]) == {"hi", "ta"}

                # Verify grouping: 'hi' translated ONLY ONCE despite both Participant A and D selecting 'hi'
                assert translate_calls.count("hi") == 1
                assert translate_calls.count("ta") == 1

                # Verify original transcript preserved + both translations stored
                tr_res = await client.get(f"/api/meetings/{meeting_id}/transcript", headers={"Authorization": f"Bearer {t_c}"})
                assert tr_res.status_code == 200
                segs = tr_res.json()
                assert len(segs) == 1
                seg_id = segs[0]["id"]
                assert segs[0]["source_text"] == "We need to complete the project by Friday."
                assert segs[0]["translations"]["hi"] == "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।"
                assert segs[0]["translations"]["ta"] == "இந்த திட்டத்தை வெள்ளிக்கிழமைக்குள் முடிக்க வேண்டும்."

                # Authorized participants receive real MP3 audio for their language
                aud_a = await client.get(f"/api/meetings/{meeting_id}/segments/{seg_id}/audio?lang=hi", headers={"Authorization": f"Bearer {t_a}"})
                assert aud_a.status_code == 200
                assert aud_a.headers["content-type"] == "audio/mpeg"
                assert len(aud_a.content) > 1000

                aud_b = await client.get(f"/api/meetings/{meeting_id}/segments/{seg_id}/audio?lang=ta", headers={"Authorization": f"Bearer {t_b}"})
                assert aud_b.status_code == 200
                assert aud_b.headers["content-type"] == "audio/mpeg"
                assert len(aud_b.content) > 1000

                # Outsider is blocked with 403
                aud_out = await client.get(f"/api/meetings/{meeting_id}/segments/{seg_id}/audio?lang=hi", headers={"Authorization": f"Bearer {t_out}"})
                assert aud_out.status_code == 403

                # Mid-meeting language switch for Participant A (hi -> en)
                sw_res = await client.patch(
                    f"/api/meetings/{meeting_id}/preferences",
                    headers={"Authorization": f"Bearer {t_a}"},
                    json={"audio_language": "en", "caption_language": "en"},
                )
                assert sw_res.status_code == 200
                assert sw_res.json()["audio_language"] == "en"
        finally:
            settings.TRANSLATION_PROVIDER = orig_tr_provider
            settings.GOOGLE_TRANSLATE_API_KEY = orig_tr_key

    asyncio.run(_run())


if __name__ == "__main__":
    test_real_elevenlabs_tts_and_cache()
    test_multi_participant_grouped_routing_and_audio_delivery()
    print("ALL_BRIDGE_TESTS_PASSED")
