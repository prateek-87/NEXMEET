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
from app.utils.security import create_access_token, get_password_hash


def test_live_openai_copilot_end_to_end():
    async def _run():
        await create_tables()
        assert settings.LLM_PROVIDER == "openai"
        assert bool(settings.OPENAI_API_KEY)

        async with AsyncSessionLocal() as db:
            u = User(
                name="Harshit Singh",
                email=f"harshit_{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=get_password_hash("Pass123!"),
                preferred_language="en",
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
                json={"meeting_url": "https://meet.google.com/abc-defg-hij", "title": "Q4 Launch Copilot Sync", "target_language": "en"},
            )
            assert m_res.status_code == 201
            meeting_id = m_res.json()["id"]

            # Send 3 realistic transcript segments via Recall.ai webhook
            utterances = [
                ("Ravi", "We are finalizing the Q4 mobile app launch and the API migration is 80% complete."),
                ("Harshit Singh", "Ravi, please handle the database backup script by Thursday."),
                ("Ravi", "Sure. Harshit Singh, you are assigned the frontend checkout integration due by Friday 5 PM."),
            ]
            for speaker, text in utterances:
                w_res = await client.post(
                    f"/api/meetings/{meeting_id}/webhooks/recall",
                    json={
                        "event": "transcript.data",
                        "data": {
                            "id": f"ev-{uuid.uuid4().hex[:8]}",
                            "data": {
                                "language_code": "en-US",
                                "words": [{"text": w} for w in text.split()],
                                "participant": {"id": speaker.lower().replace(" ", "-"), "name": speaker},
                            },
                        },
                    },
                )
                assert w_res.status_code == 200

            # 1. Dynamic Suggested Questions (real OpenAI Responses API)
            s1 = await client.get(f"/api/meetings/{meeting_id}/suggestions", headers={"Authorization": f"Bearer {tok}"})
            assert s1.status_code == 200
            sug_data = s1.json()
            assert 3 <= len(sug_data["suggestions"]) <= 5, f"Unexpected suggestions: {sug_data}"
            print("LIVE_DYNAMIC_SUGGESTIONS:", sug_data["suggestions"])

            # Verify caching on unchanged transcript
            s2 = await client.get(f"/api/meetings/{meeting_id}/suggestions", headers={"Authorization": f"Bearer {tok}"})
            assert s2.status_code == 200
            assert s2.json()["cached"] is True

            # 2. Tasks Assigned to Me (must include Harshit's checkout task, NOT Ravi's backup task)
            mt = await client.get(f"/api/meetings/{meeting_id}/my-tasks", headers={"Authorization": f"Bearer {tok}"})
            assert mt.status_code == 200
            tasks = mt.json()["tasks"]
            assert len(tasks) >= 1, f"Expected Harshit's task: {mt.json()}"
            joined_titles = " ".join(t["title"].lower() for t in tasks)
            assert "checkout" in joined_titles or "frontend" in joined_titles, f"Missing Harshit task: {tasks}"
            assert "backup" not in joined_titles, f"Incorrectly included Ravi's task: {tasks}"
            print("MY_TASKS:", tasks)

            # 3. Real-Time AI Q&A + Follow-up memory
            c1 = await client.post(
                f"/api/meetings/{meeting_id}/chat",
                headers={"Authorization": f"Bearer {tok}"},
                json={"question": "What is Harshit Singh's deadline and task?", "meeting_id": meeting_id},
            )
            assert c1.status_code == 200
            assert c1.json()["error"] is None
            assert "friday" in c1.json()["answer"].lower()
            print("LIVE_AI_CHAT_ANSWER:", c1.json()["answer"])

            # Follow-up question
            c2 = await client.post(
                f"/api/meetings/{meeting_id}/chat",
                headers={"Authorization": f"Bearer {tok}"},
                json={"question": "And what did Ravi get assigned?", "meeting_id": meeting_id},
            )
            assert c2.status_code == 200
            assert "backup" in c2.json()["answer"].lower()

            # 4. Structured MoM Generation
            mom_res = await client.post(
                f"/api/meetings/{meeting_id}/mom/generate",
                headers={"Authorization": f"Bearer {tok}"},
            )
            assert mom_res.status_code == 200
            mom = mom_res.json()
            assert mom["summary"]
            assert len(mom["action_items"]) >= 1
            print("LIVE_MOM_SUMMARY:", mom["summary"])

    asyncio.run(_run())


if __name__ == "__main__":
    test_live_openai_copilot_end_to_end()
    print("ALL_OPENAI_COPILOT_TESTS_PASSED")
