"""
Real-Time Foul & Abusive Language Detection Service.

Features:
- Multilingual support: English (en), Hindi Devanagari (hi), and Hinglish (hinglish)
- Custom DB word-list management with versioning + obfuscation/spelling-variation matching
- Context-aware classification (negations, meta-discussion, positive idioms, directed hostility)
  with optional OpenAI structured verification when enabled
- 7 configurable categories with differentiated severity levels (low | medium | high)
- Non-blocking async background processing, deduplication, and correction-safe updates
- Host/admin-only real-time WebSocket alerts without interrupting meeting audio or muting users
"""
import asyncio
from datetime import datetime
import hashlib
import json
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (
    Meeting,
    ModerationAlertPreference,
    ModerationDetection,
    ModerationWordEntry,
)
from app.utils.logger import get_logger

logger = get_logger(__name__)

CATEGORIES = (
    "profanity",
    "personal_insults",
    "abusive_language",
    "harassment",
    "threatening_language",
    "hate_discriminatory",
    "sexual_harassment",
)

SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}

CATEGORY_BASE_SEVERITY = {
    "profanity": "low",
    "personal_insults": "medium",
    "abusive_language": "medium",
    "harassment": "high",
    "threatening_language": "high",
    "hate_discriminatory": "high",
    "sexual_harassment": "high",
}

# Seed restricted terms across en, hi, hinglish (admins can customize/disable/add via API)
DEFAULT_WORD_SEED: List[Tuple[str, str, str, str]] = [
    # English
    ("fuck", "en", "profanity", "low"),
    ("shit", "en", "profanity", "low"),
    ("bitch", "en", "abusive_language", "medium"),
    ("asshole", "en", "personal_insults", "medium"),
    ("bastard", "en", "personal_insults", "medium"),
    ("idiot", "en", "personal_insults", "low"),
    ("moron", "en", "personal_insults", "low"),
    ("slut", "en", "sexual_harassment", "high"),
    ("whore", "en", "sexual_harassment", "high"),
    ("kill you", "en", "threatening_language", "high"),
    ("destroy you", "en", "threatening_language", "high"),
    ("beat you up", "en", "threatening_language", "high"),
    # Hinglish (Romanized Hindi)
    ("chutiya", "hinglish", "abusive_language", "high"),
    ("madarchod", "hinglish", "abusive_language", "high"),
    ("bhenchod", "hinglish", "abusive_language", "high"),
    ("behenchod", "hinglish", "abusive_language", "high"),
    ("harami", "hinglish", "personal_insults", "medium"),
    ("kamina", "hinglish", "personal_insults", "medium"),
    ("kamine", "hinglish", "personal_insults", "medium"),
    ("kutte", "hinglish", "personal_insults", "medium"),
    ("saala", "hinglish", "profanity", "low"),
    ("bakwas", "hinglish", "profanity", "low"),
    ("pagal", "hinglish", "personal_insults", "low"),
    ("aukat", "hinglish", "harassment", "medium"),
    ("tujhe dekh lunga", "hinglish", "threatening_language", "high"),
    ("maar dunga", "hinglish", "threatening_language", "high"),
    # Hindi (Devanagari)
    ("चूतिया", "hi", "abusive_language", "high"),
    ("मादरचोद", "hi", "abusive_language", "high"),
    ("बहनचोद", "hi", "abusive_language", "high"),
    ("हरामी", "hi", "personal_insults", "medium"),
    ("कमीना", "hi", "personal_insults", "medium"),
    ("बकवास", "hi", "profanity", "low"),
    ("मार दूंगा", "hi", "threatening_language", "high"),
    ("जान से मार", "hi", "threatening_language", "high"),
]

_LEET_MAP = str.maketrans({
    "@": "a",
    "4": "a",
    "3": "e",
    "1": "i",
    "!": "i",
    "0": "o",
    "$": "s",
    "5": "s",
    "7": "t",
    "*": "",
})

_DIRECTED_PRONOUNS = {
    "you", "your", "you're", "youre", "u", "ur",
    "tu", "tum", "tera", "teri", "tere", "tumhara", "tumhari", "tujhe", "tujhko",
    "तुम", "तू", "तेरा", "तेरी", "तुझे", "तुम्हें",
}

_META_DISCUSSION_MARKERS = (
    "do not use the word",
    "don't use the word",
    "never say the word",
    "shouldn't say",
    "avoid saying",
    "for example the word",
    "quoted",
    "in the movie",
    "in the policy",
    "profanity filter",
    "test case",
    "moderation test",
)

_POSITIVE_IDIOM_MARKERS = (
    "killing it",
    "killed it",
    "damn good",
    "hell of a good",
    "badass",
)

_THREAT_PATTERNS = (
    re.compile(r"\b(i\s+will|i'll|gonna|going\s+to)\s+(kill|hurt|beat|destroy|ruin)\s+(you|him|her|them)\b", re.I),
    re.compile(r"\b(shut\s+the\s+fuck\s+up|get\s+lost\s+idiot|nobody\s+wants\s+you\s+here)\b", re.I),
    re.compile(r"\b(tujhe\s+(maar|dekh\s+lunga|khatam)|jaan\s+se\s+maar)\b", re.I),
)


def normalize_for_matching(text: str) -> str:
    """Normalize text for obfuscation/spelling variation matching without mutating stored text."""
    nfc = unicodedata.normalize("NFC", text or "").lower()
    de_leet = nfc.translate(_LEET_MAP)
    # Collapse 3+ repeated characters (e.g. fuuuuck -> fuuck, then also 2+ for fuzzy)
    collapsed = re.sub(r"(.)\1{2,}", r"\1\1", de_leet)
    return collapsed


def _collapse_all_repeats(text: str) -> str:
    return re.sub(r"(.)\1+", r"\1", text)


async def ensure_seed_words(db: AsyncSession) -> None:
    res = await db.execute(select(ModerationWordEntry.id).limit(1))
    if res.first():
        return
    for term, lang, cat, sev in DEFAULT_WORD_SEED:
        db.add(ModerationWordEntry(
            term=term,
            language=lang,
            category=cat,
            default_severity=sev,
            is_enabled=True,
            version=1,
        ))
    await db.commit()


def _detect_language_hint(text: str, provided_lang: str) -> str:
    if any("\u0900" <= ch <= "\u097f" for ch in text):
        return "hi"
    low = text.lower()
    hinglish_cues = ("tu ", "tum ", "tera", "teri", "tujhe", "hai", "kya", "nahi", "bhai", "yaar")
    if any(cue in low for cue in hinglish_cues):
        return "hinglish"
    return (provided_lang or "en").split("-")[0].lower()


def _match_word_entry(text_norm: str, text_squeeze: str, term: str) -> bool:
    t_norm = normalize_for_matching(term)
    t_squeeze = _collapse_all_repeats(t_norm)
    if not t_norm:
        return False

    # Devanagari or multi-word phrase: substring with boundary awareness
    if any("\u0900" <= ch <= "\u097f" for ch in t_norm):
        return t_norm in text_norm

    # Word-boundary regex on normalized text
    pattern = r"(?<![a-z0-9])" + re.escape(t_norm) + r"(?![a-z0-9])"
    if re.search(pattern, text_norm):
        return True

    # Fuzzy repeated-char / stripped-asterisk match (e.g. fuuuuck -> fuk vs fk, or ch*tiya -> chtiya)
    if len(t_squeeze) >= 4:
        pat_sq = r"(?<![a-z0-9])" + re.escape(t_squeeze) + r"(?![a-z0-9])"
        if re.search(pat_sq, text_squeeze):
            return True
    return False


async def _classify_context_with_llm(
    text: str,
    candidate_term: str,
    candidate_category: str,
    candidate_severity: str,
    language: str,
) -> Optional[Dict[str, Any]]:
    """Optional OpenAI context verification to suppress false positives & refine severity."""
    if not (settings.MODERATION_USE_LLM_CONTEXT and settings.LLM_PROVIDER == "openai" and settings.OPENAI_API_KEY):
        return None
    try:
        from openai import AsyncOpenAI
        client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY, timeout=8.0, max_retries=1)
        prompt = (
            "Classify whether the following meeting transcript utterance is genuinely abusive/harassing/profane "
            "or a benign/meta/educational/idiomatic false positive.\n"
            f"Language: {language}\nCandidate term: {candidate_term}\n"
            f"Utterance: {json.dumps(text)}\n\n"
            "Return strict JSON with keys: is_abusive (boolean), category (one of profanity, personal_insults, "
            "abusive_language, harassment, threatening_language, hate_discriminatory, sexual_harassment), "
            "severity (low, medium, high), confidence (float 0..1)."
        )
        resp = await client.responses.create(
            model=settings.active_openai_model,
            input=prompt,
        )
        raw = getattr(resp, "output_text", "") or ""
        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict) and "is_abusive" in parsed:
                return parsed
    except Exception as exc:
        logger.debug(f"Moderation LLM context fallback ({type(exc).__name__})")
    return None


async def analyze_transcript_text(
    text: str,
    language: str,
    word_entries: List[ModerationWordEntry],
    confidence_threshold: float = 0.60,
    use_llm: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Analyze a single transcript text with context-aware classification.
    Returns detection dict or None if clean / below threshold / benign context.
    """
    if not text or not text.strip():
        return None

    low = text.lower()
    # 1. Context-aware benign / positive idiom / meta-discussion suppression
    if any(marker in low for marker in _POSITIVE_IDIOM_MARKERS):
        return None
    if any(marker in low for marker in _META_DISCUSSION_MARKERS):
        return None

    text_norm = normalize_for_matching(text)
    text_squeeze = _collapse_all_repeats(text_norm)
    lang_hint = _detect_language_hint(text, language)

    matched_term: Optional[str] = None
    matched_category = "profanity"
    matched_severity = "low"

    # 2. Check structural threat/harassment patterns first (high severity)
    for pat in _THREAT_PATTERNS:
        m = pat.search(text_norm)
        if m:
            matched_term = m.group(0)
            matched_category = "threatening_language"
            matched_severity = "high"
            break

    # 3. Check custom/seeded word list entries
    if not matched_term:
        best_rank = 0
        for entry in word_entries:
            if not entry.is_enabled:
                continue
            if _match_word_entry(text_norm, text_squeeze, entry.term):
                rank = SEVERITY_RANK.get(entry.default_severity, 1)
                if rank > best_rank:
                    best_rank = rank
                    matched_term = entry.term
                    matched_category = entry.category if entry.category in CATEGORIES else "profanity"
                    matched_severity = entry.default_severity if entry.default_severity in SEVERITY_RANK else "medium"

    if not matched_term:
        return None

    # 4. Context-aware scoring (never flag solely because a word is in the dictionary)
    tokens = set(re.findall(r"[\w']+", text_norm))
    has_directed_target = bool(tokens & _DIRECTED_PRONOUNS)
    has_exclamation = "!" in text or text.isupper()

    confidence = 0.68
    if matched_category in ("threatening_language", "hate_discriminatory", "sexual_harassment"):
        confidence = 0.88 if has_directed_target else 0.78
    elif matched_category in ("abusive_language", "harassment"):
        confidence = 0.84 if has_directed_target else 0.72
    elif matched_category == "personal_insults":
        # Insult directed at a participant vs casual self-deprecation ("i'm an idiot")
        if has_directed_target:
            confidence = 0.82
        elif re.search(r"\b(i am|i'm|im|myself)\b", text_norm):
            # Self-directed casual remark -> suppress false positive
            return None
        else:
            confidence = 0.64
    else:  # profanity
        confidence = 0.75 if (has_directed_target or has_exclamation) else 0.65

    # Escalate severity when directed at a person with hostile framing
    severity = matched_severity
    if has_directed_target and severity == "low" and matched_category != "profanity":
        severity = "medium"
    if has_directed_target and matched_category in ("abusive_language", "harassment", "threatening_language", "hate_discriminatory", "sexual_harassment"):
        severity = "high"

    # Optional OpenAI contextual refinement
    if use_llm:
        llm_res = await _classify_context_with_llm(text, matched_term, matched_category, severity, lang_hint)
        if llm_res is not None:
            if not llm_res.get("is_abusive"):
                return None
            cat = llm_res.get("category", matched_category)
            if cat in CATEGORIES:
                matched_category = cat
            sev = llm_res.get("severity", severity)
            if sev in SEVERITY_RANK:
                severity = sev
            try:
                confidence = max(0.0, min(1.0, float(llm_res.get("confidence", confidence))))
            except Exception:
                pass

    if confidence < confidence_threshold:
        return None

    return {
        "detected_term": matched_term,
        "category": matched_category,
        "severity": severity,
        "confidence": round(confidence, 3),
        "language": lang_hint,
    }


async def process_segment_moderation(
    meeting_id: uuid.UUID,
    segment_id: Optional[uuid.UUID],
    sequence_no: Optional[int],
    speaker_id: str,
    speaker_name: str,
    text: str,
    language: str,
    db: AsyncSession,
    use_llm: bool = True,
) -> Optional[ModerationDetection]:
    """
    Run moderation on a finalized/corrected transcript segment, persist detection,
    and notify authorized host/admin via WebSocket if alert threshold is met.
    """
    if not settings.MODERATION_ENABLED or not text or not text.strip():
        return None

    t0 = time.monotonic()
    await ensure_seed_words(db)

    m_res = await db.execute(select(Meeting).where(Meeting.id == meeting_id))
    meeting = m_res.scalar_one_or_none()
    if not meeting:
        return None

    # Dedupe key per meeting + segment (or sequence_no)
    seg_key = str(segment_id) if segment_id else f"seq:{sequence_no or hashlib.sha256(text.encode()).hexdigest()[:12]}"
    dedupe_key = f"{meeting_id}:{seg_key}"

    existing_res = await db.execute(
        select(ModerationDetection).where(ModerationDetection.dedupe_key == dedupe_key)
    )
    existing = existing_res.scalar_one_or_none()

    # Load host's alert preferences
    pref_res = await db.execute(
        select(ModerationAlertPreference).where(ModerationAlertPreference.user_id == meeting.host_user_id)
    )
    pref = pref_res.scalar_one_or_none()
    threshold = pref.confidence_threshold if pref else settings.MODERATION_CONFIDENCE_THRESHOLD

    words_res = await db.execute(select(ModerationWordEntry).where(ModerationWordEntry.is_enabled == True))
    word_entries = list(words_res.scalars().all())

    result = await analyze_transcript_text(
        text=text,
        language=language,
        word_entries=word_entries,
        confidence_threshold=threshold,
        use_llm=use_llm,
    )
    latency_ms = int((time.monotonic() - t0) * 1000)

    if not result:
        # If a transcript correction cleared a previously flagged segment, mark suppressed
        if existing and existing.original_text != text:
            existing.original_text = text
            existing.detection_status = "suppressed"
            existing.processing_latency_ms = latency_ms
            await db.commit()
        return None

    if existing:
        # Already processed this exact segment; update only if transcript was corrected
        if existing.original_text == text:
            return existing
        existing.original_text = text
        existing.detected_term = result["detected_term"]
        existing.category = result["category"]
        existing.severity = result["severity"]
        existing.confidence = result["confidence"]
        existing.language = result["language"]
        existing.processing_latency_ms = latency_ms
        det = existing
    else:
        det = ModerationDetection(
            meeting_id=meeting_id,
            segment_id=segment_id,
            sequence_no=sequence_no,
            speaker_id=speaker_id or "unknown",
            speaker_name=speaker_name or "Unknown speaker",
            detected_at=datetime.utcnow(),
            original_text=text,
            detected_term=result["detected_term"],
            category=result["category"],
            severity=result["severity"],
            confidence=result["confidence"],
            language=result["language"],
            detection_status="detected",
            review_status="pending_review",
            processing_latency_ms=latency_ms,
            dedupe_key=dedupe_key,
            alert_sent=False,
        )
        db.add(det)

    await db.commit()
    await db.refresh(det)

    # Real-time alert to authorized host/admin ONLY (never broadcast to regular participants)
    alerts_enabled = pref.alerts_enabled if pref else True
    min_sev = pref.min_alert_severity if pref else "high"
    should_alert = (
        alerts_enabled
        and not det.alert_sent
        and SEVERITY_RANK.get(det.severity, 1) >= SEVERITY_RANK.get(min_sev, 3)
    )

    if should_alert:
        from app.websocket.manager import manager
        alert_payload = {
            "type": "moderation_alert",
            "detection_id": str(det.id),
            "meeting_id": str(meeting_id),
            "segment_id": str(segment_id) if segment_id else None,
            "speaker_id": det.speaker_id,
            "speaker_name": det.speaker_name,
            "category": det.category,
            "severity": det.severity,
            "confidence": det.confidence,
            "language": det.language,
            "detected_at": det.detected_at.isoformat(),
        }
        await manager.send_to_user_in_meeting(str(meeting_id), str(meeting.host_user_id), alert_payload)
        det.alert_sent = True
        await db.commit()
        await db.refresh(det)

    return det


async def _bg_moderate_segment(
    meeting_id: uuid.UUID,
    segment_id: Optional[uuid.UUID],
    sequence_no: Optional[int],
    speaker_id: str,
    speaker_name: str,
    text: str,
    language: str,
) -> None:
    try:
        from app.database import AsyncSessionLocal
        async with AsyncSessionLocal() as db:
            await process_segment_moderation(
                meeting_id=meeting_id,
                segment_id=segment_id,
                sequence_no=sequence_no,
                speaker_id=speaker_id,
                speaker_name=speaker_name,
                text=text,
                language=language,
                db=db,
            )
    except Exception as exc:
        logger.error(f"Background moderation error: {type(exc).__name__}: {exc}")


def schedule_segment_moderation(
    meeting_id: uuid.UUID,
    segment_id: Optional[uuid.UUID],
    sequence_no: Optional[int],
    speaker_id: str,
    speaker_name: str,
    text: str,
    language: str,
) -> None:
    """Fire-and-forget async moderation so live transcript ingestion is never blocked."""
    if not settings.MODERATION_ENABLED:
        return
    try:
        asyncio.create_task(
            _bg_moderate_segment(
                meeting_id=meeting_id,
                segment_id=segment_id,
                sequence_no=sequence_no,
                speaker_id=speaker_id,
                speaker_name=speaker_name,
                text=text,
                language=language,
            )
        )
    except RuntimeError:
        pass
