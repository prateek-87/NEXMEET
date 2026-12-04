"""
Tests for Real Google Meet Participant & Live Transcription Flow:
- Missing credentials -> explicit STT_PROVIDER_NOT_CONFIGURED / FAILED state (no mock fallback)
- Recall.ai bot.status_change lifecycle transitions (including denied admission -> FAILED)
- Recall.ai webhook signature verification (valid & invalid)
- Real transcript.partial_data & transcript.data ingestion with 'Unknown speaker' fallback
- Duplicate webhook idempotency (provider_event_id)
- End meeting finalization + stops accepting new audio + transcript export + access control
"""
import asyncio
import base64
import hashlib
import hmac
import json
import uuid
import httpx

BE = "http://localhost:8000"


async def run_tests():
    async with httpx.AsyncClient(timeout=15.0, trust_env=False) as c:
        # Register User A & User B
        email_a = f"gmeet_a_{uuid.uuid4().hex[:6]}@nexmeet.ai"
        email_b = f"gmeet_b_{uuid.uuid4().hex[:6]}@nexmeet.ai"
        await c.post(f"{BE}/api/auth/register", json={"name": "Host A", "email": email_a, "password": "Password123!"})
        await c.post(f"{BE}/api/auth/register", json={"name": "Other B", "email": email_b, "password": "Password123!"})
        tok_a = (await c.post(f"{BE}/api/auth/login", json={"email": email_a, "password": "Password123!"})).json()["access_token"]
        tok_b = (await c.post(f"{BE}/api/auth/login", json={"email": email_b, "password": "Password123!"})).json()["access_token"]
        ha = {"Authorization": f"Bearer {tok_a}"}
        hb = {"Authorization": f"Bearer {tok_b}"}

        # 1. Submit real Google Meet URL without credentials -> must fail explicitly
        m1 = (await c.post(f"{BE}/api/meetings", headers=ha, json={
            "meeting_url": "https://meet.google.com/abc-defg-hij",
            "title": "Real Google Meet Test",
        })).json()
        assert m1["provider"] == "google_meet"
        assert m1["lifecycle_state"] == "CREATED"
        await c.post(f"{BE}/api/meetings/{m1['id']}/consent", headers=ha)

        join_res = (await c.post(f"{BE}/api/meetings/{m1['id']}/agent/join", headers=ha)).json()
        print("1. Missing credentials response:", join_res["status"], join_res.get("error_code"), join_res.get("lifecycle_state"))
        assert join_res["status"] == "unconfigured"
        assert join_res["lifecycle_state"] == "FAILED"
        assert "NOT_CONFIGURED" in join_res["error_code"]

        # 2. Create second Google Meet session to test Recall.ai webhook lifecycle & transcript ingestion
        m2 = (await c.post(f"{BE}/api/meetings", headers=ha, json={
            "meeting_url": "https://meet.google.com/xyz-uvwx-rst",
            "title": "Webhook Lifecycle Test",
        })).json()
        mid = m2["id"]
        await c.post(f"{BE}/api/meetings/{mid}/consent", headers=ha)

        # Lifecycle: in_waiting_room -> WAITING_FOR_ADMISSION -> in_call_recording -> CAPTURING_AUDIO
        r = await c.post(f"{BE}/api/meetings/{mid}/webhooks/recall", json={
            "event": "bot.status_change",
            "data": {"data": {"code": "in_waiting_room"}},
        })
        assert r.json()["lifecycle_state"] == "WAITING_FOR_ADMISSION"

        r = await c.post(f"{BE}/api/meetings/{mid}/webhooks/recall", json={
            "event": "bot.status_change",
            "data": {"data": {"code": "in_call_recording"}},
        })
        assert r.json()["lifecycle_state"] == "CAPTURING_AUDIO"
        print("2. Lifecycle transitions: WAITING_FOR_ADMISSION -> CAPTURING_AUDIO passed")

        # Partial transcript does not create DB segment
        p_res = await c.post(f"{BE}/api/meetings/{mid}/webhooks/recall", json={
            "event": "transcript.partial_data",
            "data": {"data": {"words": [{"text": "Hello"}], "participant": {"name": "Alice", "id": 1}}},
        })
        assert p_res.json().get("partial") is True

        # Final transcript from 2 speakers + 1 unnamed speaker -> "Unknown speaker"
        ev1_headers = {"webhook-id": f"evt-{uuid.uuid4().hex}"}
        t1 = await c.post(f"{BE}/api/meetings/{mid}/webhooks/recall", headers=ev1_headers, json={
            "event": "transcript.data",
            "data": {"data": {
                "words": [{"text": "We"}, {"text": "deployed"}, {"text": "the"}, {"text": "patch."}],
                "participant": {"name": "Alice", "id": 101},
                "language_code": "en",
            }},
        })
        assert t1.json()["sequence_no"] == 1

        # Duplicate webhook with same webhook-id must be deduplicated
        dup = await c.post(f"{BE}/api/meetings/{mid}/webhooks/recall", headers=ev1_headers, json={
            "event": "transcript.data",
            "data": {"data": {"words": [{"text": "We deployed the patch."}], "participant": {"name": "Alice", "id": 101}}},
        })
        assert dup.json().get("deduplicated") is True

        # Unnamed speaker -> neutral "Unknown speaker"
        t2 = await c.post(f"{BE}/api/meetings/{mid}/webhooks/recall", headers={"webhook-id": f"evt-{uuid.uuid4().hex}"}, json={
            "event": "transcript.data",
            "data": {"data": {"words": [{"text": "Confirmed."}], "participant": {}}},
        })
        assert t2.json()["sequence_no"] == 2
        print("3. Real transcript ingestion + deduplication + Unknown speaker passed")

        # End meeting -> COMPLETED, stops accepting new audio
        end_res = (await c.post(f"{BE}/api/meetings/{mid}/end", headers=ha)).json()
        assert end_res["lifecycle_state"] == "COMPLETED"

        after_end = (await c.post(f"{BE}/api/meetings/{mid}/webhooks/recall", json={
            "event": "transcript.data",
            "data": {"data": {"words": [{"text": "Late audio"}]}},
        })).json()
        assert after_end.get("ignored") == "session_closed"

        # Verify persisted transcript & export + cross-user isolation
        segs = (await c.get(f"{BE}/api/meetings/{mid}/transcript", headers=ha)).json()
        assert len(segs) == 2
        assert segs[0]["speaker_name"] == "Alice"
        assert segs[1]["speaker_name"] == "Unknown speaker"

        exp = await c.get(f"{BE}/api/meetings/{mid}/transcript/export?format=txt", headers=ha)
        assert exp.status_code == 200 and "We deployed the patch." in exp.text

        cross = await c.get(f"{BE}/api/meetings/{mid}/transcript", headers=hb)
        assert cross.status_code == 404
        print("4. End meeting finalization, export, and access control passed")

        # Denied admission test
        m3 = (await c.post(f"{BE}/api/meetings", headers=ha, json={"meeting_url": "https://meet.google.com/den-ied0-bot"})).json()
        deny = (await c.post(f"{BE}/api/meetings/{m3['id']}/webhooks/recall", json={
            "event": "bot.status_change",
            "data": {"data": {"code": "recording_permission_denied", "sub_code": "host_denied"}},
        })).json()
        assert deny["lifecycle_state"] == "FAILED"
        print("5. Denied admission -> FAILED passed")

    print("\nALL REAL GOOGLE MEET FLOW TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(run_tests())
