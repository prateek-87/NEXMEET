"""
Meeting Provider Connector — real Recall.ai Google Meet / Zoom / Teams cloud bot integration.
Strictly separates Demo Mode (provider == 'mock') from real meeting URLs.
Never fakes bot joins, admission, or transcripts for real meeting URLs.
"""
import base64
import hashlib
import hmac
from typing import Any, Dict, List, Optional
import httpx

from app.config import settings
from app.utils.logger import get_logger

logger = get_logger(__name__)

RECALL_STATUS_MAP = {
    "ready": "JOIN_REQUESTED",
    "joining_call": "JOIN_REQUESTED",
    "in_waiting_room": "WAITING_FOR_ADMISSION",
    "in_call_not_recording": "JOINED",
    "recording_permission_allowed": "CAPTURING_AUDIO",
    "in_call_recording": "CAPTURING_AUDIO",
    "call_ended": "FINALIZING",
    "done": "COMPLETED",
    "fatal": "FAILED",
    "recording_permission_denied": "FAILED",
    "bot_kicked_from_call": "LEFT",
    "media_expired": "COMPLETED",
}


def map_recall_status_to_lifecycle(recall_code: str) -> str:
    return RECALL_STATUS_MAP.get(recall_code, "JOIN_REQUESTED")


def validate_real_provider_config() -> Optional[Dict[str, Any]]:
    """
    Validate that all required credentials for real Google Meet / Zoom / Teams capture are present.
    Returns None if valid, or a structured error dict if configuration is missing.
    """
    missing: List[str] = []
    if not settings.RECALL_API_KEY:
        missing.append("RECALL_API_KEY")
    if not settings.PUBLIC_WEBHOOK_BASE_URL:
        missing.append("PUBLIC_WEBHOOK_BASE_URL")

    if settings.STT_PROVIDER == "mock" or not settings.STT_PROVIDER:
        missing.append("STT_PROVIDER (set to 'recallai_streaming' or 'deepgram')")
        return {
            "mode": "unconfigured",
            "error_code": "STT_PROVIDER_NOT_CONFIGURED",
            "missing_env": missing,
            "bot_id": None,
            "message": (
                "STT_PROVIDER_NOT_CONFIGURED: Real meeting transcription requires "
                "STT_PROVIDER=recallai_streaming or STT_PROVIDER=deepgram, plus "
                + ", ".join(missing)
            ),
        }

    if settings.STT_PROVIDER == "deepgram" and not settings.DEEPGRAM_API_KEY:
        missing.append("DEEPGRAM_API_KEY")
        return {
            "mode": "unconfigured",
            "error_code": "STT_PROVIDER_NOT_CONFIGURED",
            "missing_env": missing,
            "bot_id": None,
            "message": "STT_PROVIDER_NOT_CONFIGURED: DEEPGRAM_API_KEY is required when STT_PROVIDER=deepgram.",
        }

    if missing:
        return {
            "mode": "unconfigured",
            "error_code": "PROVIDER_NOT_CONFIGURED",
            "missing_env": missing,
            "bot_id": None,
            "message": f"Missing required environment variable(s): {', '.join(missing)}",
        }

    return None


async def dispatch_cloud_bot(
    meeting_id: str,
    meeting_url: str,
    provider: str,
    transcription_language: str = "auto",
) -> Dict[str, Any]:
    """
    Dispatch a cloud bot to join a meeting URL.
    - provider == 'mock': explicit Demo Mode (dev only).
    - Real meeting URLs (google_meet, zoom, teams): requires real Recall.ai + STT credentials.
    """
    if provider == "mock":
        return {"mode": "mock", "bot_id": None, "message": "Running in Demo Mode"}

    config_error = validate_real_provider_config()
    if config_error:
        return config_error

    return await _dispatch_recall_bot(meeting_id, meeting_url, transcription_language=transcription_language)


def validate_stt_language_support(stt_provider: str, language_code: str) -> Dict[str, Any]:
    """Validate whether the configured STT provider supports the requested language (never silently falls back to 'en')."""
    lang = (language_code or "auto").split("-")[0].lower().strip()
    recallai_streaming_supported = {
        "auto", "en", "hi", "es", "fr", "de", "ar", "ja", "ta", "te", "ml", "kn", "bn", "mr", "gu", "pa",
    }
    deepgram_supported = {
        "auto", "en", "hi", "es", "fr", "de", "ja", "ta",
    }
    if stt_provider == "deepgram":
        supported = lang in deepgram_supported
        return {
            "supported": supported,
            "provider": "deepgram",
            "language": lang,
            "reason": None if supported else f"Deepgram streaming does not support '{lang}'; use recallai_streaming or auto.",
        }
    supported = lang in recallai_streaming_supported
    return {
        "supported": supported,
        "provider": "recallai_streaming",
        "language": lang,
        "reason": None if supported else f"STT provider does not support '{lang}'.",
    }


async def _dispatch_recall_bot(
    meeting_id: str,
    meeting_url: str,
    transcription_language: str = "auto",
) -> Dict[str, Any]:
    base_url = f"https://{settings.RECALL_REGION}.recall.ai/api/v1/bot/"
    webhook_url = f"{settings.PUBLIC_WEBHOOK_BASE_URL.rstrip('/')}/api/meetings/{meeting_id}/webhooks/recall"

    stt_lang = (transcription_language or "auto").split("-")[0].lower().strip() or "auto"
    transcript_provider: Dict[str, Any]
    if settings.STT_PROVIDER == "deepgram":
        dg_cfg: Dict[str, Any] = {"detect_language": True} if stt_lang == "auto" else {"language": stt_lang}
        transcript_provider = {"deepgram_streaming": dg_cfg}
    else:
        transcript_provider = {
            "recallai_streaming": {
                "mode": "prioritize_low_latency" if stt_lang == "en" else "prioritize_accuracy",
                "language_code": stt_lang,
            }
        }

    payload: Dict[str, Any] = {
        "meeting_url": meeting_url,
        "bot_name": "NAXMEET AI Participant",
        "recording_config": {
            "video_mixed_mp4": {},
            "transcript": {
                "provider": transcript_provider,
                "diarization": {
                    "use_separate_streams_when_available": True,
                },
            },
            "realtime_endpoints": [
                {
                    "type": "webhook",
                    "url": webhook_url,
                    "events": [
                        "transcript.data",
                        "transcript.partial_data",
                        "participant_events.join",
                        "participant_events.leave",
                        "participant_events.update",
                    ],
                }
            ],
        },
    }

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                base_url,
                headers={
                    "Authorization": f"Token {settings.RECALL_API_KEY}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=20,
            )
            if resp.status_code >= 400:
                detail = resp.text[:400]
                logger.error(f"Recall.ai create bot HTTP {resp.status_code}: {detail}")
                return {
                    "mode": "error",
                    "error_code": "PROVIDER_JOIN_FAILED",
                    "bot_id": None,
                    "message": f"Recall.ai bot creation failed ({resp.status_code}): {detail}",
                }
            data = resp.json()
            logger.info(f"Dispatched Recall.ai bot {data.get('id')} for meeting {meeting_id}")
            return {
                "mode": "recall",
                "bot_id": data.get("id"),
                "status": data.get("status_changes", []),
            }
    except Exception as e:
        logger.error(f"Recall.ai dispatch failed: {e}")
        return {
            "mode": "error",
            "error_code": "PROVIDER_NETWORK_ERROR",
            "bot_id": None,
            "message": f"Recall.ai connection error: {e}",
        }


async def get_recall_bot_status(bot_id: str) -> Optional[Dict[str, Any]]:
    if not settings.RECALL_API_KEY or not bot_id:
        return None
    url = f"https://{settings.RECALL_REGION}.recall.ai/api/v1/bot/{bot_id}/"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                url,
                headers={"Authorization": f"Token {settings.RECALL_API_KEY}"},
                timeout=10,
            )
            if resp.status_code == 200:
                return resp.json()
    except Exception as e:
        logger.warning(f"Recall bot status poll error ({bot_id}): {e}")
    return None


async def fetch_recall_final_transcript(bot_id: str) -> List[Dict[str, Any]]:
    """Fetch finalized transcript utterances from Recall.ai media_shortcuts.transcript."""
    bot_data = await get_recall_bot_status(bot_id)
    if not bot_data:
        return []
    recs = bot_data.get("recordings") or []
    if not recs:
        return []
    tr_data = ((recs[-1].get("media_shortcuts") or {}).get("transcript") or {}).get("data") or {}
    dl_url = tr_data.get("download_url")
    if not dl_url:
        return []
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=20) as client:
            resp = await client.get(dl_url)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, list) else []
    except Exception as e:
        logger.warning(f"Recall final transcript fetch error ({bot_id}): {e}")
    return []


async def fetch_recall_participants(bot_id: str) -> List[Dict[str, Any]]:
    """Fetch participant list from Recall.ai media_shortcuts.participant_events when available."""
    bot_data = await get_recall_bot_status(bot_id)
    if not bot_data:
        return []
    recs = bot_data.get("recordings") or []
    if not recs:
        return []
    pe_data = ((recs[-1].get("media_shortcuts") or {}).get("participant_events") or {}).get("data") or {}
    dl_url = pe_data.get("participants_download_url")
    if not dl_url:
        return []
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=15) as client:
            resp = await client.get(dl_url)
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, list) else []
    except Exception as e:
        logger.warning(f"Recall participants fetch error ({bot_id}): {e}")
    return []


async def leave_recall_bot(bot_id: str) -> bool:
    if not settings.RECALL_API_KEY or not bot_id:
        return False
    url = f"https://{settings.RECALL_REGION}.recall.ai/api/v1/bot/{bot_id}/leave_call/"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Token {settings.RECALL_API_KEY}"},
                timeout=5,
            )
            return resp.status_code < 400
    except Exception as e:
        logger.warning(f"Recall bot leave_call error ({bot_id}): {e}")
        return False


def verify_recall_webhook_signature(headers: Dict[str, str], raw_body: bytes) -> bool:
    """
    Verify Standard Webhooks HMAC-SHA256 signature sent by Recall.ai when RECALL_WEBHOOK_SECRET is set.
    Headers: webhook-id, webhook-timestamp, webhook-signature.
    """
    secret = settings.RECALL_WEBHOOK_SECRET.strip()
    if not secret:
        return True

    wh_id = headers.get("webhook-id", "")
    wh_ts = headers.get("webhook-timestamp", "")
    wh_sig = headers.get("webhook-signature", "")
    if not (wh_id and wh_ts and wh_sig):
        return False

    # Support whsec_<base64> or raw secret
    secret_bytes = (
        base64.b64decode(secret.removeprefix("whsec_"))
        if secret.startswith("whsec_")
        else secret.encode("utf-8")
    )
    signed_content = f"{wh_id}.{wh_ts}.".encode("utf-8") + raw_body
    expected_b64 = base64.b64encode(
        hmac.new(secret_bytes, signed_content, hashlib.sha256).digest()
    ).decode("utf-8")

    # webhook-signature may contain space-separated "v1,<sig>" entries
    for part in wh_sig.split(" "):
        sig_val = part.split(",", 1)[1] if "," in part else part
        if hmac.compare_digest(sig_val, expected_b64):
            return True
    return False
