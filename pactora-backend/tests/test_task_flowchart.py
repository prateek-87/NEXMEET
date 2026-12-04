import asyncio
from datetime import date, timedelta
import os
import sys
import time
import uuid

from httpx import ASGITransport, AsyncClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import AsyncSessionLocal, create_tables
from app.main import app
from app.models import ActionItem, Meeting, User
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


def test_task_flowchart_end_to_end():
    async def _run():
        await create_tables()
        set_redis_client_for_testing(SharedTestRedis())

        try:
            async with AsyncSessionLocal() as db:
                tag = uuid.uuid4().hex[:6]
                u1 = User(
                    name=f"Aarav_{tag}",
                    email=f"aarav_{tag}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                )
                u2 = User(
                    name=f"Meera_{tag}",
                    email=f"meera_{tag}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                )
                db.add_all([u1, u2])
                await db.commit()
                await db.refresh(u1)
                await db.refresh(u2)

                m1 = Meeting(
                    host_user_id=u1.id,
                    title="Sprint Planning",
                    provider="google_meet",
                    meeting_url="https://meet.google.com/tf-111",
                    target_language="en",
                    status="active",
                )
                m2 = Meeting(
                    host_user_id=u2.id,
                    title="Design Review",
                    provider="google_meet",
                    meeting_url="https://meet.google.com/tf-222",
                    target_language="en",
                    status="active",
                )
                db.add_all([m1, m2])
                await db.commit()
                await db.refresh(m1)
                await db.refresh(m2)

                yesterday = (date.today() - timedelta(days=1)).isoformat()
                next_week = (date.today() + timedelta(days=7)).isoformat()

                t1 = ActionItem(
                    meeting_id=m1.id,
                    title="Finalize Q4 Security Report",
                    description="Complete security audit write-up",
                    owner=u1.name,
                    assigned_by="CTO",
                    assignee_user_id=u1.id,
                    due_date=yesterday,
                    priority="high",
                    status="open",
                )
                t2 = ActionItem(
                    meeting_id=m1.id,
                    title="Deploy Budget Report",
                    description="Publish Q4 budget numbers",
                    owner=u1.name,
                    assigned_by="Finance Lead",
                    assignee_user_id=u1.id,
                    due_date=next_week,
                    priority="medium",
                    status="in_progress",
                )
                t3 = ActionItem(
                    meeting_id=m2.id,
                    title="Redesign Landing Hero",
                    owner=u2.name,
                    assigned_by="Design Lead",
                    assignee_user_id=u2.id,
                    due_date=next_week,
                    priority="low",
                    status="open",
                )
                db.add_all([t1, t2, t3])
                await db.commit()
                await db.refresh(t1)
                await db.refresh(t2)
                await db.refresh(t3)

                u1_id, u2_id, m1_id = u1.id, u2.id, m1.id
                t1_id, t2_id, t3_id = str(t1.id), str(t2.id), str(t3.id)

            tok1 = create_access_token({"sub": str(u1_id)})
            tok2 = create_access_token({"sub": str(u2_id)})

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Task retrieval isolation per user
                f1 = await client.get("/api/tasks/my-flowchart", headers={"Authorization": f"Bearer {tok1}"})
                assert f1.status_code == 200
                d1 = f1.json()
                assert d1["summary"]["total"] == 2
                assert d1["summary"]["overdue"] == 1
                assert d1["summary"]["in_progress"] == 1
                assert {t["id"] for t in d1["tasks"]} == {t1_id, t2_id}

                f2 = await client.get("/api/tasks/my-flowchart", headers={"Authorization": f"Bearer {tok2}"})
                assert f2.status_code == 200
                assert {t["id"] for t in f2.json()["tasks"]} == {t3_id}

                # 2. Unauthorized user cannot update or read/write notes on another user's task
                unauth_patch = await client.patch(
                    f"/api/action-items/{t1_id}",
                    headers={"Authorization": f"Bearer {tok2}"},
                    json={"status": "completed"},
                )
                assert unauth_patch.status_code == 403

                unauth_note = await client.put(
                    f"/api/action-items/{t1_id}/notes",
                    headers={"Authorization": f"Bearer {tok2}"},
                    json={"content": "Snooping note"},
                )
                assert unauth_note.status_code == 403

                # 3. Checkbox completion + persistence + reopen
                comp = await client.patch(
                    f"/api/action-items/{t1_id}",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"status": "completed"},
                )
                assert comp.status_code == 200
                assert comp.json()["status"] == "completed"
                assert comp.json()["completed_at"] is not None
                assert comp.json()["owner"] == f"Aarav_{tag}"

                # Progress reflects 50% completion
                f1_after = (await client.get("/api/tasks/my-flowchart", headers={"Authorization": f"Bearer {tok1}"})).json()
                assert f1_after["summary"]["completed"] == 1
                assert f1_after["summary"]["completion_percentage"] == 50

                # Reopen task
                reopen = await client.patch(
                    f"/api/action-items/{t1_id}",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"status": "open"},
                )
                assert reopen.status_code == 200
                assert reopen.json()["status"] == "open"
                assert reopen.json()["completed_at"] is None

                # 4. Personal note creation, editing & persistence across new login token
                n1 = await client.put(
                    f"/api/action-items/{t1_id}/notes",
                    headers={"Authorization": f"Bearer {tok1}"},
                    json={"content": "Remember to attach penetration test summary"},
                )
                assert n1.status_code == 200

                fresh_tok1 = create_access_token({"sub": str(u1_id)})
                f1_relogin = (await client.get("/api/tasks/my-flowchart", headers={"Authorization": f"Bearer {fresh_tok1}"})).json()
                t1_reloaded = next(t for t in f1_relogin["tasks"] if t["id"] == t1_id)
                assert t1_reloaded["personal_note"] == "Remember to attach penetration test summary"

                # 5. AI Chatbot natural-language commands
                c1 = await client.post(
                    f"/api/meetings/{m1_id}/chat",
                    headers={"Authorization": f"Bearer {fresh_tok1}"},
                    json={"meeting_id": str(m1_id), "question": "Show my assigned tasks"},
                )
                assert c1.status_code == 200
                assert c1.json()["structured"]["kind"] == "task_flowchart"
                assert len(c1.json()["structured"]["tasks"]) == 2

                # Ambiguous completion asks for confirmation without updating
                c_amb = await client.post(
                    f"/api/meetings/{m1_id}/chat",
                    headers={"Authorization": f"Bearer {fresh_tok1}"},
                    json={"meeting_id": str(m1_id), "question": "Mark task Report as completed"},
                )
                assert c_amb.status_code == 200
                assert "Multiple tasks match" in c_amb.json()["answer"]

                # Exact completion via chatbot
                c_exact = await client.post(
                    f"/api/meetings/{m1_id}/chat",
                    headers={"Authorization": f"Bearer {fresh_tok1}"},
                    json={"meeting_id": str(m1_id), "question": "Mark Finalize Q4 Security Report as completed"},
                )
                assert c_exact.status_code == 200
                assert c_exact.json()["structured"]["summary"]["completed"] == 1

                # Add note via chatbot
                c_note = await client.post(
                    f"/api/meetings/{m1_id}/chat",
                    headers={"Authorization": f"Bearer {fresh_tok1}"},
                    json={"meeting_id": str(m1_id), "question": "Add a note to task Deploy Budget Report: Wait for CFO signoff"},
                )
                assert c_note.status_code == 200
                t2_updated = next(t for t in c_note.json()["structured"]["tasks"] if t["id"] == t2_id)
                assert t2_updated["personal_note"] == "Wait for CFO signoff"

        finally:
            set_redis_client_for_testing(None)

    asyncio.run(_run())


if __name__ == "__main__":
    test_task_flowchart_end_to_end()
    print("ALL TASK FLOWCHART TESTS PASSED")
