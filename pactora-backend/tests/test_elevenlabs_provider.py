import asyncio
import os
import sys
import uuid

from httpx import ASGITransport, AsyncClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings
from app.database import AsyncSessionLocal, create_tables
from app.main import app
from app.models import User
from app.services.translation_service import translate_segment_text, validate_translation_provider_config
from app.utils.security import create_access_token, get_password_hash


def test_elevenlabs_provider_validation_and_real_utterance():
    async def _run():
        await create_tables()

        # 1. Verify .env has TRANSLATION_PROVIDER=elevenlabs and ELEVENLABS_API_KEY configured
        assert settings.TRANSLATION_PROVIDER == "elevenlabs"
        assert bool(settings.ELEVENLABS_API_KEY)
        cfg = validate_translation_provider_config()
        assert cfg["provider"] == "elevenlabs"
        assert cfg["configured"] is True
        assert cfg["error"] is None

        # 2. Verify translate_segment_text with English -> Hindi produces real Hindi translation
        res = await translate_segment_text("Let's finalize the project by Friday.", "en", "hi")
        assert res["translation_status"] == "completed", f"Unexpected failure: {res}"
        assert res["translated_text"] and res["translated_text"] != "Let's finalize the project by Friday."
        print("LIVE_EN_TO_HI:", res["translated_text"])

        # 3. Verify Recall.ai webhook with English utterance and Hindi participant produces Hindi text + ElevenLabs MP3 audio
        async with AsyncSessionLocal() as db:
            u = User(
                name="Hindi Listener",
                email=f"hi_{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=get_password_hash("Pass123!"),
                preferred_language="hi",
            )
            db.add(u)
            await db.commit()
            await db.refresh(u)
            uid = u.id

        tok = create_access_token({"sub": str(uid)})
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            m_res = await client.post(
                "/api/meetings",
                headers={"Authorization": f"Bearer {tok}"},
                json={"meeting_url": "https://meet.google.com/abc-defg-hij", "title": "ElevenLabs Live Test", "target_language": "hi"},
            )
            assert m_res.status_code == 201
            meeting_id = m_res.json()["id"]

            w_res = await client.post(
                f"/api/meetings/{meeting_id}/webhooks/recall",
                json={
                    "event": "transcript.data",
                    "data": {
                        "id": f"ev-{uuid.uuid4().hex[:8]}",
                        "data": {
                            "language_code": "en-US",
                            "words": [{"text": "Harshit"}, {"text": "Singh"}, {"text": "will"}, {"text": "complete"}, {"text": "the"}, {"text": "backend"}, {"text": "task"}, {"text": "by"}, {"text": "Friday."}],
                            "participant": {"id": "p1", "name": "Harshit Singh"},
                        },
                    },
                },
            )
            assert w_res.status_code == 200
            assert w_res.json()["translation_status"] == "completed"
            assert "hi" in w_res.json().get("audio_languages", [])

            tr_res = await client.get(f"/api/meetings/{meeting_id}/transcript", headers={"Authorization": f"Bearer {tok}"})
            assert tr_res.status_code == 200
            segs = tr_res.json()
            assert len(segs) == 1
            seg_id = segs[0]["id"]
            assert segs[0]["source_text"] == "Harshit Singh will complete the backend task by Friday."
            assert segs[0]["translated_text"] and segs[0]["translation_status"] == "completed"

            # Verify ElevenLabs MP3 audio is served for that segment
            aud_res = await client.get(f"/api/meetings/{meeting_id}/segments/{seg_id}/audio?lang=hi", headers={"Authorization": f"Bearer {tok}"})
            assert aud_res.status_code == 200
            assert aud_res.headers["content-type"] == "audio/mpeg"
            assert len(aud_res.content) > 1000

            # 4. Verify chatbot answers participant-specific assignment queries
            chat_res = await client.post(
                f"/api/meetings/{meeting_id}/chat",
                headers={"Authorization": f"Bearer {tok}"},
                json={"question": "Harshit Singh ko kya assign kiya gaya hai?", "meeting_id": meeting_id},
            )
            assert chat_res.status_code == 200
            ans = chat_res.json()["answer"]
            assert "Harshit Singh" in ans
            assert "backend task" in ans

    asyncio.run(_run())


if __name__ == "__main__":
    test_elevenlabs_provider_validation_and_real_utterance()
    print("ALL_ELEVENLABS_PROVIDER_TESTS_PASSED")
