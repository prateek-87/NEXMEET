import uuid
from datetime import datetime
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, EmailStr, field_validator


# ---- Auth Schemas ----
class UserRegister(BaseModel):
    name: str
    email: EmailStr
    password: str
    preferred_language: str = "en"


class UserLogin(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: Optional["UserOut"] = None


class RefreshRequest(BaseModel):
    refresh_token: str


# ---- User Schemas ----
class UserOut(BaseModel):
    id: uuid.UUID
    name: str
    email: str
    preferred_language: str
    role: str
    workspace_id: Optional[uuid.UUID]
    created_at: datetime

    class Config:
        from_attributes = True


class MeetingRecordingOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: Optional[str] = None
    meeting_provider: Optional[str] = None
    meeting_url: Optional[str] = None
    status: str
    format: str
    quality: str
    file_size_bytes: Optional[int] = None
    duration_seconds: Optional[int] = None
    participants: List[str] = []
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    retention_days: int = 90
    error_message: Optional[str] = None
    playback_url: Optional[str] = None
    has_file: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class UserUpdate(BaseModel):
    name: Optional[str] = None
    preferred_language: Optional[str] = None


# ---- Meeting Schemas ----
class MeetingCreate(BaseModel):
    meeting_url: str
    title: Optional[str] = "Untitled Meeting"
    source_language: Optional[str] = "auto"
    transcription_language: Optional[str] = "auto"
    target_language: Optional[str] = None


class MeetingLanguageUpdate(BaseModel):
    target_language: str
    source_language: Optional[str] = None
    transcription_language: Optional[str] = None


class MeetingOut(BaseModel):
    id: uuid.UUID
    provider: str
    meeting_url: str
    external_meeting_id: Optional[str]
    title: str
    host_user_id: uuid.UUID
    status: str
    lifecycle_state: str = "CREATED"
    failure_reason: Optional[str] = None
    consent_status: str
    source_language: str = "auto"
    transcription_language: str = "auto"
    target_language: str = "en"
    transcript_finalized: bool = False
    start_time: Optional[datetime]
    end_time: Optional[datetime]
    created_at: datetime

    class Config:
        from_attributes = True


class MeetingRecordingOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: Optional[str] = None
    meeting_provider: Optional[str] = None
    meeting_url: Optional[str] = None
    status: str
    format: str
    quality: str
    file_size_bytes: Optional[int] = None
    duration_seconds: Optional[int] = None
    participants: List[str] = []
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    retention_days: int = 90
    error_message: Optional[str] = None
    playback_url: Optional[str] = None
    has_file: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class AgentStatusOut(BaseModel):
    agent_status: str
    provider_bot_id: Optional[str] = None
    last_error: Optional[str] = None
    heartbeat_at: Optional[datetime]
    capture_gap: bool
    gap_start: Optional[datetime]
    gap_end: Optional[datetime]


class MeetingWithAgentOut(MeetingOut):
    agent: Optional[AgentStatusOut]


# ---- Transcript Schemas ----
class TranscriptSegmentOut(BaseModel):
    id: uuid.UUID
    sequence_no: int
    start_time: datetime
    end_time: datetime
    speaker_id: str
    speaker_name: str
    source_language: str
    language_detected: Optional[str] = None
    provider_event_id: Optional[str] = None
    source_text: str
    translations: Dict[str, str]
    target_language: Optional[str] = None
    translated_text: Optional[str] = None
    translation_status: str = "pending"
    translation_error: Optional[str] = None
    translation_latency_ms: Optional[int] = None
    tts_latency_ms: Optional[int] = None
    audio_languages: List[str] = []
    confidence: float
    is_final: bool

    class Config:
        from_attributes = True


class MeetingRecordingOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: Optional[str] = None
    meeting_provider: Optional[str] = None
    meeting_url: Optional[str] = None
    status: str
    format: str
    quality: str
    file_size_bytes: Optional[int] = None
    duration_seconds: Optional[int] = None
    participants: List[str] = []
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    retention_days: int = 90
    error_message: Optional[str] = None
    playback_url: Optional[str] = None
    has_file: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ---- Chat Schemas ----
class ChatRequest(BaseModel):
    question: str
    meeting_id: uuid.UUID
    mode: str = "meeting"  # meeting | general


class ChatResponse(BaseModel):
    answer: str
    source_segments: List[Dict[str, Any]]
    has_context: bool
    error: Optional[str] = None
    message_id: Optional[str] = None
    structured: Optional[Dict[str, Any]] = None


class DynamicSuggestionsOut(BaseModel):
    suggestions: List[str]
    updated_at: Optional[str] = None
    cached: bool = False
    segment_count: int = 0


class ParticipantPreferenceUpdate(BaseModel):
    audio_language: Optional[str] = None
    caption_language: Optional[str] = None
    audio_mode: Optional[str] = None
    original_audio_enabled: Optional[bool] = None
    translated_audio_enabled: Optional[bool] = None
    is_muted: Optional[bool] = None
    captions_visible: Optional[bool] = None


class ParticipantPreferenceOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    user_id: uuid.UUID
    audio_language: str
    caption_language: str
    audio_mode: str
    original_audio_enabled: bool
    translated_audio_enabled: bool
    is_muted: bool
    captions_visible: bool
    updated_at: datetime

    class Config:
        from_attributes = True


class MeetingRecordingOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: Optional[str] = None
    meeting_provider: Optional[str] = None
    meeting_url: Optional[str] = None
    status: str
    format: str
    quality: str
    file_size_bytes: Optional[int] = None
    duration_seconds: Optional[int] = None
    participants: List[str] = []
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    retention_days: int = 90
    error_message: Optional[str] = None
    playback_url: Optional[str] = None
    has_file: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class ChatMessageOut(BaseModel):
    id: uuid.UUID
    role: str
    content: str
    has_context: bool
    source_segments: List[Dict[str, Any]]
    error_message: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


class MeetingRecordingOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: Optional[str] = None
    meeting_provider: Optional[str] = None
    meeting_url: Optional[str] = None
    status: str
    format: str
    quality: str
    file_size_bytes: Optional[int] = None
    duration_seconds: Optional[int] = None
    participants: List[str] = []
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    retention_days: int = 90
    error_message: Optional[str] = None
    playback_url: Optional[str] = None
    has_file: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ---- Catch-up Schemas ----
class CatchUpRequest(BaseModel):
    from_sequence: int
    to_sequence: Optional[int] = None
    window_minutes: int = 5


class SpeakerTimelineEntry(BaseModel):
    speaker: str
    from_time: str
    to_time: str
    summary: str
    topics: List[str] = []


class CatchUpOut(BaseModel):
    id: uuid.UUID
    from_sequence: int
    to_sequence: int
    missed_duration_seconds: int
    summary: str
    topics: List[str]
    decisions: List[str]
    action_items: List[Dict[str, Any]]
    speaker_timeline: List[Dict[str, Any]]
    generated_at: datetime

    class Config:
        from_attributes = True


class MeetingRecordingOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: Optional[str] = None
    meeting_provider: Optional[str] = None
    meeting_url: Optional[str] = None
    status: str
    format: str
    quality: str
    file_size_bytes: Optional[int] = None
    duration_seconds: Optional[int] = None
    participants: List[str] = []
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    retention_days: int = 90
    error_message: Optional[str] = None
    playback_url: Optional[str] = None
    has_file: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


# ---- MoM Schemas ----
class MoMOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    summary: str
    topics: List[str]
    decisions: List[Dict[str, Any]]
    action_items: List[Dict[str, Any]]
    is_reviewed: bool
    is_shared: bool
    generated_at: datetime

    class Config:
        from_attributes = True


class MeetingRecordingOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: Optional[str] = None
    meeting_provider: Optional[str] = None
    meeting_url: Optional[str] = None
    status: str
    format: str
    quality: str
    file_size_bytes: Optional[int] = None
    duration_seconds: Optional[int] = None
    participants: List[str] = []
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    retention_days: int = 90
    error_message: Optional[str] = None
    playback_url: Optional[str] = None
    has_file: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class MoMUpdate(BaseModel):
    summary: Optional[str] = None
    decisions: Optional[List[Dict[str, Any]]] = None
    action_items: Optional[List[Dict[str, Any]]] = None
    is_reviewed: Optional[bool] = None
    is_shared: Optional[bool] = None


# ---- Action Item Schemas ----
class ActionItemOut(BaseModel):
    id: uuid.UUID
    meeting_id: Optional[uuid.UUID] = None
    title: str
    description: Optional[str] = None
    owner: Optional[str]
    assigned_by: Optional[str] = None
    assignee_user_id: Optional[uuid.UUID] = None
    due_date: Optional[str]
    priority: str = "medium"
    status: str
    completed_at: Optional[datetime] = None
    source_segment_ids: List[str]
    created_at: datetime

    class Config:
        from_attributes = True


class MeetingRecordingOut(BaseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: Optional[str] = None
    meeting_provider: Optional[str] = None
    meeting_url: Optional[str] = None
    status: str
    format: str
    quality: str
    file_size_bytes: Optional[int] = None
    duration_seconds: Optional[int] = None
    participants: List[str] = []
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    retention_days: int = 90
    error_message: Optional[str] = None
    playback_url: Optional[str] = None
    has_file: bool = False
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class ActionItemUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    owner: Optional[str] = None
    due_date: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None
