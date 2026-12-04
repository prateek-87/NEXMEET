"""
ElevenLabs Multilingual TTS Service for NEXMEET Universal Language Bridge.
Note: ElevenLabs Realtime Translation (/v1/translation/realtime) is Enterprise-only (HTTP 403 on standard keys).
This service uses the verified working /v1/text-to-speech/{voice_id} endpoint with eleven_multilingual_v2
and caches synthesized MP3 segments in a bounded in-memory LRU cache (no permanent disk audio storage).
"""
from collections import OrderedDict
import time
from typing import Any, Dict, Optional

import httpx

from app.config import settings
from app.services.translation_service import normalize_lang_code
from app.utils.logger import get_logger

logger = get_logger(__name__)

# Languages verified supported by ElevenLabs eleven_multilingual_v2 among the requested set
ELEVENLABS_AUDIO_LANGUAGES: Dict[str, Dict[str, str]] = {
    "en": {"name": "English", "native": "English", "flag": "🇬🇧"},
    "hi": {"name": "Hindi", "native": "हिन्दी", "flag": "🇮🇳"},
    "ta": {"name": "Tamil", "native": "தமிழ்", "flag": "🇮🇳"},
    "es": {"name": "Spanish", "native": "Español", "flag": "🇪🇸"},
    "fr": {"name": "French", "native": "Français", "flag": "🇫🇷"},
    "de": {"name": "German", "native": "Deutsch", "flag": "🇩🇪"},
    "ar": {"name": "Arabic", "native": "العربية", "flag": "🇸🇦"},
    "ja": {"name": "Japanese", "native": "日本語", "flag": "🇯🇵"},
}

# Full caption language list (text translation)
CAPTION_LANGUAGES: Dict[str, Dict[str, str]] = {
    **ELEVENLABS_AUDIO_LANGUAGES,
    "te": {"name": "Telugu", "native": "తెలుగు", "flag": "🇮🇳"},
    "ml": {"name": "Malayalam", "native": "മലയാളം", "flag": "🇮🇳"},
    "kn": {"name": "Kannada", "native": "ಕನ್ನಡ", "flag": "🇮🇳"},
    "bn": {"name": "Bengali", "native": "বাংলা", "flag": "🇮🇳"},
    "mr": {"name": "Marathi", "native": "मराठी", "flag": "🇮🇳"},
    "gu": {"name": "Gujarati", "native": "ગુજરાતી", "flag": "🇮🇳"},
    "pa": {"name": "Punjabi", "native": "ਪੰਜਾਬੀ", "flag": "🇮🇳"},
}

_MAX_CACHE_ITEMS = 200
_audio_cache: "OrderedDict[str, bytes]" = OrderedDict()


def _cache_key(segment_id: str, target_lang: str) -> str:
    return f"{segment_id}:{normalize_lang_code(target_lang)}"


def get_cached_audio(segment_id: str, target_lang: str) -> Optional[bytes]:
    key = _cache_key(segment_id, target_lang)
    data = _audio_cache.get(key)
    if data is not None:
        _audio_cache.move_to_end(key)
    return data


def _store_cached_audio(segment_id: str, target_lang: str, audio_bytes: bytes) -> None:
    key = _cache_key(segment_id, target_lang)
    _audio_cache[key] = audio_bytes
    _audio_cache.move_to_end(key)
    while len(_audio_cache) > _MAX_CACHE_ITEMS:
        _audio_cache.popitem(last=False)


def is_audio_language_supported(lang: str) -> bool:
    code = normalize_lang_code(lang)
    if code in ELEVENLABS_AUDIO_LANGUAGES:
        return True
    # OpenAI TTS fallback supports broader multilingual text (including Gujarati, Bengali, Marathi, etc.) when configured
    if code in CAPTION_LANGUAGES and bool((settings.OPENAI_API_KEY or "").strip()):
        return True
    return False


async def synthesize_translated_audio(
    text: str,
    target_lang: str,
    segment_id: str,
    meeting_id: str,
) -> Dict[str, Any]:
    """
    Synthesize translated text into MP3 audio via ElevenLabs eleven_multilingual_v2.
    Returns {ok, audio_url, latency_ms, cached, error}.
    """
    lang = normalize_lang_code(target_lang)
    if not text or not text.strip():
        return {"ok": False, "audio_url": None, "latency_ms": 0, "cached": False, "error": "Empty text"}

    if not settings.ELEVENLABS_TRANSLATION_ENABLED:
        return {
            "ok": False,
            "audio_url": None,
            "latency_ms": 0,
            "cached": False,
            "error": "ELEVENLABS_TRANSLATION_ENABLED is false.",
        }

    if not (settings.ELEVENLABS_API_KEY or "").strip():
        return {
            "ok": False,
            "audio_url": None,
            "latency_ms": 0,
            "cached": False,
            "error": "ELEVENLABS_API_KEY is not configured.",
        }

    if not is_audio_language_supported(lang):
        return {
            "ok": False,
            "audio_url": None,
            "latency_ms": 0,
            "cached": False,
            "error": f"Language '{lang}' TTS is not supported by configured providers.",
        }

    audio_url = f"/api/meetings/{meeting_id}/segments/{segment_id}/audio?lang={lang}"
    cached = get_cached_audio(segment_id, lang)
    if cached is not None:
        return {"ok": True, "audio_url": audio_url, "latency_ms": 0, "cached": True, "error": None}

    # If ElevenLabs eleven_multilingual_v2 does not support this language (e.g. Gujarati 'gu'),
    # use OpenAI multilingual TTS (gpt-4o-mini-tts) when OPENAI_API_KEY is configured.
    if lang not in ELEVENLABS_AUDIO_LANGUAGES:
        if not (settings.OPENAI_API_KEY or "").strip():
            return {
                "ok": False,
                "audio_url": None,
                "latency_ms": 0,
                "cached": False,
                "error": f"Language '{lang}' is not supported by ElevenLabs eleven_multilingual_v2 and OPENAI_API_KEY is not configured.",
            }
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    "https://api.openai.com/v1/audio/speech",
                    headers={
                        "Authorization": f"Bearer {settings.OPENAI_API_KEY}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": "gpt-4o-mini-tts",
                        "voice": "alloy",
                        "input": text,
                        "response_format": "mp3",
                        "instructions": f"Speak clearly in {CAPTION_LANGUAGES.get(lang, {}).get('name', lang)} language.",
                    },
                    timeout=20,
                )
                resp.raise_for_status()
                audio_bytes = resp.content
            if not audio_bytes:
                raise ValueError("OpenAI TTS returned empty audio payload")
            _store_cached_audio(segment_id, lang, audio_bytes)
            latency_ms = int((time.perf_counter() - t0) * 1000)
            return {"ok": True, "audio_url": audio_url, "latency_ms": latency_ms, "cached": False, "error": None}
        except Exception as e:
            latency_ms = int((time.perf_counter() - t0) * 1000)
            logger.error(f"OpenAI TTS fallback failed (lang={lang}, seg={segment_id}): {e}")
            return {
                "ok": False,
                "audio_url": None,
                "latency_ms": latency_ms,
                "cached": False,
                "error": f"TTS unavailable for '{lang}': {str(e)}",
            }

    voice_id = (settings.ELEVENLABS_VOICE_ID or "").strip() or "JBFqnCBsd6RMkjVDRZzb"
    model_id = (settings.ELEVENLABS_MODEL_ID or "").strip() or "eleven_multilingual_v2"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                url,
                headers={
                    "xi-api-key": settings.ELEVENLABS_API_KEY,
                    "Content-Type": "application/json",
                    "Accept": "audio/mpeg",
                },
                json={
                    "text": text,
                    "model_id": model_id,
                    "output_format": "mp3_44100_128",
                },
                timeout=15,
            )
            resp.raise_for_status()
            audio_bytes = resp.content
        if not audio_bytes:
            raise ValueError("ElevenLabs returned empty audio payload")
        _store_cached_audio(segment_id, lang, audio_bytes)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return {"ok": True, "audio_url": audio_url, "latency_ms": latency_ms, "cached": False, "error": None}
    except Exception as e:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        logger.error(f"ElevenLabs TTS failed (lang={lang}, seg={segment_id}): {e}")
        return {
            "ok": False,
            "audio_url": None,
            "latency_ms": latency_ms,
            "cached": False,
            "error": f"ElevenLabs TTS error: {str(e)}",
        }
