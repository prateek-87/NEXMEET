import asyncio
import os
import sys
import time
import uuid
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.database import AsyncSessionLocal, create_tables
from app.main import app
from app.models import Meeting, ModerationDetection, TranscriptSegment, User
from app.services.moderation_service import ensure_seed_words, process_segment_moderation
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


def test_moderation_end_to_end():
    async def _run():
        await create_tables()
        set_redis_client_for_testing(SharedTestRedis())

        try:
            async with AsyncSessionLocal() as db:
                await ensure_seed_words(db)

                host = User(
                    name="Mod Host",
                    email=f"mod_host_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                    role="participant",
                )
                outsider = User(
                    name="Mod Outsider",
                    email=f"mod_out_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                    role="participant",
                )
                admin = User(
                    name="Mod Admin",
                    email=f"mod_adm_{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password=get_password_hash("Pass123!"),
                    preferred_language="en",
                    role="admin",
                )
                db.add_all([host, outsider, admin])
                await db.commit()
                await db.refresh(host)
                await db.refresh(outsider)
                await db.refresh(admin)

                meeting = Meeting(
                    host_user_id=host.id,
                    title="Moderation Test Meeting",
                    provider="google_meet",
                    meeting_url="https://meet.google.com/mod-test-123",
                    target_language="en",
                    consent_status="granted",
                    status="active",
                )
                db.add(meeting)
                await db.commit()
                await db.refresh(meeting)

                seg1_id = uuid.uuid4()
                seg2_id = uuid.uuid4()
                seg3_id = uuid.uuid4()
                seg_fp_id = uuid.uuid4()
                seg_obf_id = uuid.uuid4()

                with patch("app.websocket.manager.manager.send_to_user_in_meeting", new=AsyncMock()) as mock_ws_alert:
                    # 1. English high-severity threat -> detected + real-time alert sent once
                    det_en = await process_segment_moderation(
                        meeting.id, seg1_id, 1, "spk_1", "Vikram",
                        "I will kill you if you ship this!", "en", db, use_llm=False
                    )
                    assert det_en is not None
                    assert det_en.category == "threatening_language"
                    assert det_en.severity == "high"
                    assert det_en.speaker_name == "Vikram"
                    assert det_en.alert_sent is True
                    assert mock_ws_alert.await_count == 1

                    # Duplicate event for same segment_id must NOT create duplicate or re-alert
                    det_dup = await process_segment_moderation(
                        meeting.id, seg1_id, 1, "spk_1", "Vikram",
                        "I will kill you if you ship this!", "en", db, use_llm=False
                    )
                    assert det_dup.id == det_en.id
                    assert mock_ws_alert.await_count == 1

                    # 2. Hinglish detection
                    det_hing = await process_segment_moderation(
                        meeting.id, seg2_id, 2, "spk_2", "Rohan",
                        "Tu ek number ka chutiya hai!", "hinglish", db, use_llm=False
                    )
                    assert det_hing is not None
                    assert det_hing.language == "hinglish"
                    assert det_hing.severity == "high"

                    # 3. Hindi Devanagari detection
                    det_hi = await process_segment_moderation(
                        meeting.id, seg3_id, 3, "spk_3", "Amit",
                        "तुम बहुत हरामी हो", "hi", db, use_llm=False
                    )
                    assert det_hi is not None
                    assert det_hi.language == "hi"

                    # 4. Obfuscated spelling variation (f*ck / fuuuuck)
                    det_obf = await process_segment_moderation(
                        meeting.id, seg_obf_id, 4, "spk_4", "Sam",
                        "What the fuuuuck are you doing?", "en", db, use_llm=False
                    )
                    assert det_obf is not None

                    # 5. Contextual false positives must NOT be flagged
                    fp1 = await process_segment_moderation(
                        meeting.id, seg_fp_id, 5, "spk_5", "Priya",
                        "You are killing it on the demo today, damn good work!", "en", db, use_llm=False
                    )
                    assert fp1 is None

                    fp2 = await process_segment_moderation(
                        meeting.id, uuid.uuid4(), 6, "spk_5", "Priya",
                        "Policy says do not use the word idiot in client calls.", "en", db, use_llm=False
                    )
                    assert fp2 is None

                    # 6. Transcript correction clearing a previous detection
                    await process_segment_moderation(
                        meeting.id, seg_obf_id, 4, "spk_4", "Sam",
                        "What the heck are you doing?", "en", db, use_llm=False
                    )
                    refreshed = await db.execute(select(ModerationDetection).where(ModerationDetection.id == det_obf.id))
                    assert refreshed.scalar_one().detection_status == "suppressed"

                host_id, outsider_id, admin_id, meeting_id, det_en_id = (
                    host.id, outsider.id, admin.id, meeting.id, det_en.id
                )

            host_tok = create_access_token({"sub": str(host_id)})
            out_tok = create_access_token({"sub": str(outsider_id)})
            adm_tok = create_access_token({"sub": str(admin_id)})

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 7. Unauthorized user cannot view meeting moderation report (403)
                r_unauth = await client.get(
                    f"/api/meetings/{meeting_id}/moderation-report",
                    headers={"Authorization": f"Bearer {out_tok}"},
                )
                assert r_unauth.status_code == 403

                # Host can view meeting moderation report (with rate-limit headers intact)
                r_host = await client.get(
                    f"/api/meetings/{meeting_id}/moderation-report",
                    headers={"Authorization": f"Bearer {host_tok}"},
                )
                assert r_host.status_code == 200
                assert "X-RateLimit-Limit" in r_host.headers
                rep = r_host.json()
                assert rep["total_detected_incidents"] == 3  # seg1, seg2, seg3 (seg_obf was suppressed on correction)
                assert rep["confirmed_violations"] == 0

                # 8. Admin review (confirm violation) & analytics
                rev = await client.patch(
                    f"/api/admin/moderation/detections/{det_en_id}/review",
                    headers={"Authorization": f"Bearer {adm_tok}"},
                    json={"review_status": "confirmed_violation"},
                )
                assert rev.status_code == 200
                assert rev.json()["review_status"] == "confirmed_violation"

                ana = await client.get(
                    "/api/admin/moderation/analytics",
                    headers={"Authorization": f"Bearer {adm_tok}"},
                )
                assert ana.status_code == 200
                assert ana.json()["confirmed_violations"] >= 1

                # 9. Custom word-list management (admin only)
                w_unauth = await client.post(
                    "/api/admin/moderation/words",
                    headers={"Authorization": f"Bearer {host_tok}"},
                    json={"term": "toxicphrase", "language": "en", "category": "harassment", "default_severity": "high"},
                )
                assert w_unauth.status_code == 403

                w_add = await client.post(
                    "/api/admin/moderation/words",
                    headers={"Authorization": f"Bearer {adm_tok}"},
                    json={"term": "toxicphrase", "language": "en", "category": "harassment", "default_severity": "high"},
                )
                assert w_add.status_code == 201
                wid = w_add.json()["id"]

                w_del = await client.delete(
                    f"/api/admin/moderation/words/{wid}",
                    headers={"Authorization": f"Bearer {adm_tok}"},
                )
                assert w_del.status_code == 200

        finally:
            set_redis_client_for_testing(None)

    asyncio.run(_run())


if __name__ == "__main__":
    test_moderation_end_to_end()
    print("ALL MODERATION TESTS PASSED")
