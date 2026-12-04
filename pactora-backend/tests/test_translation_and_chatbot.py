import asyncio
import json
import os
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings
from app.database import create_tables, AsyncSessionLocal
from app.main import app
from app.models import Meeting, TranscriptSegment, User
from app.services.ai_service import SYSTEM_PROMPT, ask_ai_chat, generate_mom
from app.services.translation_service import translate_segment_text
from app.utils.security import create_access_token, get_password_hash


def test_google_translation_success_and_failure():
    async def _run():
        orig_provider = settings.TRANSLATION_PROVIDER
        orig_key = settings.GOOGLE_TRANSLATE_API_KEY
        try:
            settings.TRANSLATION_PROVIDER = "google"
            settings.GOOGLE_TRANSLATE_API_KEY = "test-google-key"

            mock_resp = MagicMock()
            mock_resp.raise_for_status = MagicMock()
            mock_resp.json.return_value = {
                "data": {"translations": [{"translatedText": "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।"}]}
            }

            with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_resp)):
                res = await translate_segment_text("Let's complete the project by Friday.", "en", "hi")
                assert res["translation_status"] == "completed"
                assert res["target_language"] == "hi"
                assert res["translated_text"] == "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।"
                assert res["error"] is None

            # Failure must NOT silently return original text
            with patch("httpx.AsyncClient.post", new=AsyncMock(side_effect=RuntimeError("403 Forbidden"))):
                fail_res = await translate_segment_text("Let's complete the project by Friday.", "en", "hi")
                assert fail_res["translation_status"] == "failed"
                assert fail_res["translated_text"] is None
                assert "403 Forbidden" in (fail_res["error"] or "")

            # Mock provider must NOT fake "[Hindi] ..."
            settings.TRANSLATION_PROVIDER = "mock"
            mock_res = await translate_segment_text("Hello world", "en", "hi")
            assert mock_res["translation_status"] == "failed"
            assert mock_res["translated_text"] is None
            assert "mock" in (mock_res["error"] or "").lower()
        finally:
            settings.TRANSLATION_PROVIDER = orig_provider
            settings.GOOGLE_TRANSLATE_API_KEY = orig_key

    asyncio.run(_run())


def test_ai_chat_grounding_memory_and_errors():
    async def _run():
        orig_provider = settings.LLM_PROVIDER
        orig_key = settings.OPENAI_API_KEY
        try:
            segments = [
                {
                    "id": "seg-1",
                    "sequence_no": 1,
                    "speaker_name": "Alice",
                    "source_text": "We decided to launch on Friday with a budget of $50,000.",
                    "start_time": "2026-12-04T10:00:00",
                }
            ]

            # Mock provider uses extractive transcript search when segments exist (no fabricated claims)
            settings.LLM_PROVIDER = "mock"
            settings.OPENAI_API_KEY = ""
            res_mock = await ask_ai_chat("What was decided?", segments)
            assert res_mock["has_context"] is True
            assert res_mock["error"] is None
            assert "Alice" in res_mock["answer"]

            # OpenAI provider with missing key returns explicit error
            settings.LLM_PROVIDER = "openai"
            settings.OPENAI_API_KEY = ""
            res_no_key = await ask_ai_chat("What was decided?", segments)
            assert res_no_key["has_context"] is False
            assert res_no_key["error"] is not None

            # OpenAI provider passes system prompt + history + transcript
            settings.LLM_PROVIDER = "openai"
            settings.OPENAI_API_KEY = "sk-test"

            captured_kwargs = {}

            async def fake_post(self, url, **kwargs):
                captured_kwargs.update(kwargs)
                resp = MagicMock()
                resp.raise_for_status = MagicMock()
                resp.json.return_value = {
                    "choices": [{"message": {"content": "Alice stated the launch is on Friday with a $50,000 budget [#1]."}}]
                }
                return resp

            with patch("httpx.AsyncClient.post", new=fake_post):
                res_ok = await ask_ai_chat(
                    "What is the deadline?",
                    segments,
                    history=[{"role": "user", "content": "What was discussed?"}, {"role": "assistant", "content": "Launch & budget."}],
                    meeting_title="Q4 Launch Sync",
                )
                assert res_ok["error"] is None
                assert res_ok["has_context"] is True
                assert "Friday" in res_ok["answer"]
                assert len(res_ok["source_segments"]) == 1
                msgs = captured_kwargs["json"]["messages"]
                assert msgs[0]["role"] == "system"
                assert msgs[0]["content"] == SYSTEM_PROMPT
                assert msgs[1]["content"] == "What was discussed?"
                assert "Alice: We decided to launch on Friday" in msgs[-1]["content"]

            # generate_mom without real LLM must not fabricate fake decisions/action_items
            settings.LLM_PROVIDER = "mock"
            mom = await generate_mom(segments)
            assert mom["decisions"] == []
            assert mom["action_items"] == []
        finally:
            settings.LLM_PROVIDER = orig_provider
            settings.OPENAI_API_KEY = orig_key

    asyncio.run(_run())


def test_webhook_translation_dedup_retranslate_and_chat_isolation():
    async def _run():
        await create_tables()
        orig_tr_provider = settings.TRANSLATION_PROVIDER
        orig_tr_key = settings.GOOGLE_TRANSLATE_API_KEY
        orig_llm_provider = settings.LLM_PROVIDER
        orig_llm_key = settings.OPENAI_API_KEY

        try:
            async with AsyncSessionLocal() as db:
                u1 = User(
                    name="Host One",
                    email=f"host1_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="hi",
                )
                u2 = User(
                    name="Other User",
                    email=f"other_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                )
                db.add_all([u1, u2])
                await db.commit()
                await db.refresh(u1)
                await db.refresh(u2)
                u1_id, u2_id = u1.id, u2.id

            t1 = create_access_token({"sub": str(u1_id)})
            t2 = create_access_token({"sub": str(u2_id)})

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Create meeting with Hindi target language
                create_res = await client.post(
                    "/api/meetings",
                    headers={"Authorization": f"Bearer {t1}"},
                    json={"meeting_url": "https://meet.google.com/abc-defg-hij", "title": "Sync", "target_language": "hi"},
                )
                assert create_res.status_code == 201
                meeting_id = create_res.json()["id"]
                assert create_res.json()["target_language"] == "hi"

                # Attach external_meeting_id (recall bot id) for webhook lookup
                bot_id = f"bot-{uuid.uuid4().hex[:8]}"
                async with AsyncSessionLocal() as db:
                    m = (await db.get(Meeting, uuid.UUID(meeting_id)))
                    m.external_meeting_id = bot_id
                    await db.commit()

                # 2. Simulate Recall.ai webhook with missing speaker + real Google translation mock
                settings.TRANSLATION_PROVIDER = "google"
                settings.GOOGLE_TRANSLATE_API_KEY = "test-google-key"

                import httpx as _httpx
                orig_post = _httpx.AsyncClient.post

                async def smart_post(self_client, url, *args, **kwargs):
                    if str(url).startswith("http://test") or str(url).startswith("/"):
                        return await orig_post(self_client, url, *args, **kwargs)
                    resp = MagicMock()
                    resp.raise_for_status = MagicMock()
                    resp.json.return_value = {
                        "data": {"translations": [{"translatedText": "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।"}]}
                    }
                    return resp

                ev_id = f"ev-{uuid.uuid4().hex[:8]}"
                webhook_payload = {
                    "event": "transcript.data",
                    "data": {
                        "id": ev_id,
                        "bot": {"id": bot_id},
                        "data": {
                            "language_code": "en-US",
                            "words": [{"text": "Let's"}, {"text": "complete"}, {"text": "the"}, {"text": "project"}, {"text": "by"}, {"text": "Friday."}],
                            "participant": {"id": "p1", "name": ""},
                        },
                    },
                }

                with patch("httpx.AsyncClient.post", new=smart_post):
                    w1 = await client.post(f"/api/meetings/{meeting_id}/webhooks/recall", json=webhook_payload)
                    assert w1.status_code == 200
                    assert w1.json()["translation_status"] == "completed"

                    # Duplicate event must be deduplicated
                    w2 = await client.post(f"/api/meetings/{meeting_id}/webhooks/recall", json=webhook_payload)
                    assert w2.status_code == 200
                    assert w2.json().get("deduplicated") is True

                # 3. Verify transcript stored original + translated + Unknown speaker
                tr_res = await client.get(f"/api/meetings/{meeting_id}/transcript", headers={"Authorization": f"Bearer {t1}"})
                assert tr_res.status_code == 200
                segs = tr_res.json()
                assert len(segs) == 1
                assert segs[0]["speaker_name"] == "Unknown speaker"
                assert segs[0]["source_text"] == "Let's complete the project by Friday."
                assert segs[0]["translated_text"] == "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।"
                assert segs[0]["target_language"] == "hi"
                assert segs[0]["translation_status"] == "completed"

                # 4. Switch language to French & retranslate in-place (no duplicate rows)
                lang_res = await client.patch(
                    f"/api/meetings/{meeting_id}/language",
                    headers={"Authorization": f"Bearer {t1}"},
                    json={"target_language": "fr"},
                )
                assert lang_res.status_code == 200
                assert lang_res.json()["target_language"] == "fr"

                async def smart_post_fr(self_client, url, *args, **kwargs):
                    if str(url).startswith("http://test") or str(url).startswith("/"):
                        return await orig_post(self_client, url, *args, **kwargs)
                    resp = MagicMock()
                    resp.raise_for_status = MagicMock()
                    resp.json.return_value = {
                        "data": {"translations": [{"translatedText": "Terminons le projet d'ici vendredi."}]}
                    }
                    return resp

                with patch("httpx.AsyncClient.post", new=smart_post_fr):
                    re_res = await client.post(
                        f"/api/meetings/{meeting_id}/retranslate",
                        headers={"Authorization": f"Bearer {t1}"},
                    )
                    assert re_res.status_code == 200
                    assert re_res.json()["updated"] == 1

                tr_res2 = await client.get(f"/api/meetings/{meeting_id}/transcript", headers={"Authorization": f"Bearer {t1}"})
                segs2 = tr_res2.json()
                assert len(segs2) == 1
                assert segs2[0]["translated_text"] == "Terminons le projet d'ici vendredi."
                assert segs2[0]["translations"]["hi"] == "हमें शुक्रवार तक प्रोजेक्ट पूरा करना है।"
                assert segs2[0]["translations"]["fr"] == "Terminons le projet d'ici vendredi."

                # 5. Chat endpoint: user 1 can chat & persist history; user 2 gets 404 (isolated)
                settings.LLM_PROVIDER = "openai"
                settings.OPENAI_API_KEY = "sk-test"
                async def smart_post_ai(self_client, url, *args, **kwargs):
                    if str(url).startswith("http://test") or str(url).startswith("/"):
                        return await orig_post(self_client, url, *args, **kwargs)
                    resp = MagicMock()
                    resp.raise_for_status = MagicMock()
                    resp.json.return_value = {
                        "choices": [{"message": {"content": "The project is due Friday."}}]
                    }
                    return resp

                with patch("httpx.AsyncClient.post", new=smart_post_ai):
                    c1 = await client.post(
                        f"/api/meetings/{meeting_id}/chat",
                        headers={"Authorization": f"Bearer {t1}"},
                        json={"question": "When is the project due?", "meeting_id": meeting_id},
                    )
                    assert c1.status_code == 200
                    assert "Friday" in c1.json()["answer"]

                c2 = await client.post(
                    f"/api/meetings/{meeting_id}/chat",
                    headers={"Authorization": f"Bearer {t2}"},
                    json={"question": "When is the project due?", "meeting_id": meeting_id},
                )
                assert c2.status_code == 404

                hist = await client.get(f"/api/meetings/{meeting_id}/chat", headers={"Authorization": f"Bearer {t1}"})
                assert hist.status_code == 200
                assert len(hist.json()) == 2

                clr = await client.delete(f"/api/meetings/{meeting_id}/chat", headers={"Authorization": f"Bearer {t1}"})
                assert clr.status_code == 200
                hist_after = await client.get(f"/api/meetings/{meeting_id}/chat", headers={"Authorization": f"Bearer {t1}"})
                assert len(hist_after.json()) == 0
        finally:
            settings.TRANSLATION_PROVIDER = orig_tr_provider
            settings.GOOGLE_TRANSLATE_API_KEY = orig_tr_key
            settings.LLM_PROVIDER = orig_llm_provider
            settings.OPENAI_API_KEY = orig_llm_key

    asyncio.run(_run())


if __name__ == "__main__":
    test_google_translation_success_and_failure()
    test_ai_chat_grounding_memory_and_errors()
    test_webhook_translation_dedup_retranslate_and_chat_isolation()
    print("ALL_TESTS_PASSED")
