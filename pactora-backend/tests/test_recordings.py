import asyncio
from datetime import datetime, timedelta
import os
import sys
import uuid
from unittest.mock import AsyncMock, patch

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings
from app.database import AsyncSessionLocal, create_tables
from app.main import app
from app.models import AgentSession, AuditEvent, Meeting, MeetingRecording, TranscriptSegment, User
from app.services.recording_service import (
    create_signed_stream_token,
    map_lifecycle_to_recording_status,
    sync_recording_from_recall,
    verify_signed_stream_token,
)
from app.utils.security import create_access_token, get_password_hash


def test_signed_stream_token_and_status_mapping():
    rec_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    tok = create_signed_stream_token(rec_id, user_id, expires_seconds=120)
    assert verify_signed_stream_token(tok, rec_id) == user_id
    assert verify_signed_stream_token(tok, str(uuid.uuid4())) is None
    assert verify_signed_stream_token(tok + "tamper", rec_id) is None

    assert map_lifecycle_to_recording_status("JOIN_REQUESTED", "in_waiting_room") == "starting"
    assert map_lifecycle_to_recording_status("CAPTURING_AUDIO", "in_call_recording") == "recording"
    assert map_lifecycle_to_recording_status("FINALIZING", "call_ended") == "processing"
    assert map_lifecycle_to_recording_status("COMPLETED") == "completed"
    assert map_lifecycle_to_recording_status("FAILED", "fatal") == "failed"
    assert map_lifecycle_to_recording_status("LEFT", "bot_kicked_from_call") == "interrupted"


def test_recordings_sync_stream_range_sync_transcript_and_delete():
    async def _run():
        await create_tables()

        async with AsyncSessionLocal() as db:
            owner = User(
                name="Owner User",
                email=f"rec_owner_{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=get_password_hash("Pass123!"),
                preferred_language="en",
            )
            other = User(
                name="Other User",
                email=f"rec_other_{uuid.uuid4().hex[:8]}@example.com",
                hashed_password=get_password_hash("Pass123!"),
                preferred_language="en",
            )
            db.add_all([owner, other])
            await db.commit()
            await db.refresh(owner)
            await db.refresh(other)

            meeting = Meeting(
                host_user_id=owner.id,
                title="Video Recording Architecture Review",
                provider="google_meet",
                meeting_url="https://meet.google.com/rec-test-123",
                target_language="en",
                consent_status="granted",
                status="ended",
                lifecycle_state="COMPLETED",
            )
            db.add(meeting)
            await db.commit()
            await db.refresh(meeting)

            agent = AgentSession(
                meeting_id=meeting.id,
                provider_bot_id=f"bot_{uuid.uuid4().hex[:8]}",
                agent_status="ended",
            )
            db.add(agent)

            t0 = datetime(2026, 12, 4, 10, 0, 0)
            seg1 = TranscriptSegment(
                meeting_id=meeting.id,
                sequence_no=1,
                start_time=t0 + timedelta(seconds=12),
                end_time=t0 + timedelta(seconds=18),
                speaker_id="spk_1",
                speaker_name="Harshit",
                source_language="en",
                source_text="Let's finalize the video recording rollout.",
                is_final=True,
            )
            seg2 = TranscriptSegment(
                meeting_id=meeting.id,
                sequence_no=2,
                start_time=t0 + timedelta(seconds=45),
                end_time=t0 + timedelta(seconds=52),
                speaker_id="spk_2",
                speaker_name="Ananya",
                source_language="en",
                source_text="MP4 storage and Range streaming are ready.",
                is_final=True,
            )
            db.add_all([seg1, seg2])
            await db.commit()

            fake_mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"A" * 64)
            os.makedirs(settings.RECORDINGS_STORAGE_DIR, exist_ok=True)
            dest_path = os.path.abspath(os.path.join(settings.RECORDINGS_STORAGE_DIR, f"{meeting.id}.mp4"))

            async def _fake_download(url: str, mid: uuid.UUID):
                with open(dest_path, "wb") as f:
                    f.write(fake_mp4_bytes)
                return dest_path, len(fake_mp4_bytes)

            mock_bot_payload = {
                "id": agent.provider_bot_id,
                "status_changes": [{"code": "done"}],
                "recordings": [
                    {
                        "id": f"rec_{uuid.uuid4().hex[:8]}",
                        "started_at": "2026-12-04T10:00:00Z",
                        "completed_at": "2026-12-04T10:02:30Z",
                        "status": {"code": "done"},
                        "media_shortcuts": {
                            "video_mixed": {
                                "data": {
                                    "download_url": "https://s3.example.com/presigned/video.mp4"
                                }
                            }
                        },
                    }
                ],
            }

            with (
                patch("app.services.recording_service.get_recall_bot_status", new=AsyncMock(return_value=mock_bot_payload)),
                patch("app.services.recording_service._download_mp4_from_url", new=_fake_download),
            ):
                rec = await sync_recording_from_recall(meeting, db)

            assert rec.status == "completed"
            assert rec.duration_seconds == 150
            assert rec.file_size_bytes == len(fake_mp4_bytes)
            assert set(rec.participants) == {"Harshit", "Ananya"}
            assert os.path.exists(dest_path)

            recording_id = str(rec.id)
            owner_id = owner.id
            other_id = other.id

        owner_tok = create_access_token({"sub": str(owner_id)})
        other_tok = create_access_token({"sub": str(other_id)})

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. List + Search
            list_res = await client.get(
                "/api/recordings",
                params={"q": "Architecture", "status": "completed", "sort": "newest"},
                headers={"Authorization": f"Bearer {owner_tok}"},
            )
            assert list_res.status_code == 200
            items = list_res.json()
            assert any(item["id"] == recording_id and item["has_file"] is True for item in items)

            # 2. Detail + synchronized transcript offsets
            det_res = await client.get(
                f"/api/recordings/{recording_id}",
                headers={"Authorization": f"Bearer {owner_tok}"},
            )
            assert det_res.status_code == 200
            detail = det_res.json()
            assert detail["recording"]["id"] == recording_id
            assert [s["offset_seconds"] for s in detail["segments"]] == [12, 45]

            # 3. Signed HTTP Range streaming (206 Partial Content)
            playback_url = detail["recording"]["playback_url"]
            assert playback_url
            stream_res = await client.get(playback_url, headers={"Range": "bytes=0-15"})
            assert stream_res.status_code == 206
            assert stream_res.headers["content-range"] == f"bytes 0-15/{len(fake_mp4_bytes)}"
            assert stream_res.content == fake_mp4_bytes[:16]

            # Unauthenticated stream must fail
            unauth_stream = await client.get(f"/api/recordings/{recording_id}/stream")
            assert unauth_stream.status_code == 401

            # 4. Download endpoint
            dl_res = await client.get(
                f"/api/recordings/{recording_id}/download",
                headers={"Authorization": f"Bearer {owner_tok}"},
            )
            assert dl_res.status_code == 200
            assert dl_res.content == fake_mp4_bytes

            # 5. Cross-user isolation
            other_det = await client.get(
                f"/api/recordings/{recording_id}",
                headers={"Authorization": f"Bearer {other_tok}"},
            )
            assert other_det.status_code == 404

            other_del = await client.delete(
                f"/api/recordings/{recording_id}",
                headers={"Authorization": f"Bearer {other_tok}"},
            )
            assert other_del.status_code == 404

            # 6. Delete recording (removes DB row + local file + creates audit event)
            del_res = await client.delete(
                f"/api/recordings/{recording_id}",
                headers={"Authorization": f"Bearer {owner_tok}"},
            )
            assert del_res.status_code == 200
            assert del_res.json()["deleted"] is True
            assert not os.path.exists(dest_path)

        async with AsyncSessionLocal() as db:
            rec_check = await db.execute(select(MeetingRecording).where(MeetingRecording.id == uuid.UUID(recording_id)))
            assert rec_check.scalar_one_or_none() is None
            aud_res = await db.execute(
                select(AuditEvent).where(
                    AuditEvent.actor_id == owner_id,
                    AuditEvent.event_type == "recording_deleted",
                )
            )
            assert aud_res.scalar_one_or_none() is not None

    asyncio.run(_run())


if __name__ == "__main__":
    test_signed_stream_token_and_status_mapping()
    test_recordings_sync_stream_range_sync_transcript_and_delete()
    print("ALL RECORDING TESTS PASSED")
