# NEXMEET Real-Time Foul & Abusive Language Detection

## Architecture Overview
The Foul & Abusive Language Detection module hooks asynchronously into NEXMEET's existing transcript pipeline (Recall.ai `transcript.data` webhook and WebSocket `live_utterance` handler) via `schedule_segment_moderation()` in `app/services/moderation_service.py`.

- **Zero audio duplication:** Reuses the existing Recall.ai STT and Local Mic Bridge transcript pipeline.
- **Non-blocking execution:** Runs in a background async task (`asyncio.create_task`) after `TranscriptSegment` is persisted, never delaying live captions or Language Bridge translation.
- **Original transcript integrity:** `TranscriptSegment.source_text` is never mutated or censored.

## Supported Languages & Categories
- **Languages:** English (`en`), Hindi Devanagari (`hi`), and Romanized Hinglish (`hinglish`), with obfuscation/leetspeak/repeated-character normalization (`normalize_for_matching`).
- **7 Categories:** `profanity`, `personal_insults`, `abusive_language`, `harassment`, `threatening_language`, `hate_discriminatory`, `sexual_harassment`.
- **3 Severity Levels:** `low`, `medium`, `high`, determined by category weight + directed hostility context (pronouns, imperative/threat framing, and optional OpenAI context classification when `LLM_PROVIDER=openai`).

## False-Positive & Privacy Controls
- Never flags a word solely because it exists in the dictionary:
  - Suppresses benign idioms (`killing it`, `damn good`), meta/policy discussions (`do not use the word...`, `profanity filter`), and casual self-directed remarks.
  - Enforces configurable `MODERATION_CONFIDENCE_THRESHOLD` (`0.60` default).
- **Real-Time Alerts:** Sent via `manager.send_to_user_in_meeting(...)` **only** to the authorized meeting host/admin when severity meets `min_alert_severity`, deduplicated per segment (`alert_sent` + `dedupe_key`), and never mutes or bans participants automatically.
- **Access Control:**
  - `GET /api/meetings/{id}/moderation-report` is restricted to the meeting host or `admin`.
  - `/api/admin/moderation/*` analytics, false-positive review, and custom word-list management are restricted strictly to `admin` via `require_admin`, with every change recorded in `AuditEvent`.

## Known Limitations
1. **Language coverage:** Initial seed dictionaries and context heuristics target English, Hindi (Devanagari), and Hinglish; other languages rely on custom admin word entries and optional OpenAI context classification.
2. **STT & speaker attribution accuracy:** Detection accuracy depends on upstream Recall.ai / browser STT transcription quality and speaker diarization (`speaker_name` / `speaker_id`).
3. **Sarcasm & subtle code-switching:** Rule-based fallback heuristics may miss subtle sarcasm or novel slang when `LLM_PROVIDER` is offline; admins can mark `false_positive` or `confirmed_violation` in `/admin-moderation`.
