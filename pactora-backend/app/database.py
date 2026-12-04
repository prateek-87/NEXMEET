import os
import tempfile
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from app.config import settings

_db_url = settings.DATABASE_URL
if os.environ.get("VERCEL") and ("localhost" in _db_url or "127.0.0.1" in _db_url or not _db_url):
    _tmp_db = os.path.join(tempfile.gettempdir(), "nexmeet.db").replace("\\", "/")
    _db_url = f"sqlite+aiosqlite:///{_tmp_db}"

_is_sqlite = _db_url.startswith("sqlite")
_engine_kwargs = {"echo": settings.APP_ENV == "development"}
if not _is_sqlite:
    _engine_kwargs.update({"pool_pre_ping": True, "pool_size": 10, "max_overflow": 20})

engine = create_async_engine(
    _db_url,
    **_engine_kwargs,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


async def create_tables():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if _is_sqlite:
            from sqlalchemy import text
            migrations = [
                ("meetings", "lifecycle_state", "VARCHAR(50) DEFAULT 'CREATED'"),
                ("meetings", "failure_reason", "TEXT"),
                ("meetings", "source_language", "VARCHAR(16) DEFAULT 'auto'"),
                ("meetings", "transcription_language", "VARCHAR(16) DEFAULT 'auto'"),
                ("meetings", "target_language", "VARCHAR(16) DEFAULT 'en'"),
                ("meetings", "transcript_finalized", "BOOLEAN DEFAULT 0"),
                ("agent_sessions", "provider_bot_id", "VARCHAR(255)"),
                ("agent_sessions", "last_error", "TEXT"),
                ("transcript_segments", "language_detected", "VARCHAR(20)"),
                ("transcript_segments", "provider_event_id", "VARCHAR(255)"),
                ("transcript_segments", "target_language", "VARCHAR(16)"),
                ("transcript_segments", "translated_text", "TEXT"),
                ("transcript_segments", "translation_status", "VARCHAR(32) DEFAULT 'pending'"),
                ("transcript_segments", "translation_error", "TEXT"),
                ("transcript_segments", "translation_latency_ms", "INTEGER"),
                ("action_items", "description", "TEXT"),
                ("action_items", "assigned_by", "VARCHAR(255)"),
                ("action_items", "assignee_user_id", "CHAR(32)"),
                ("action_items", "priority", "VARCHAR(20) DEFAULT 'medium'"),
                ("action_items", "completed_at", "DATETIME"),
                ("transcript_segments", "tts_latency_ms", "INTEGER"),
                ("transcript_segments", "audio_languages", "JSON DEFAULT '[]'"),
            ]
            for table, col, col_type in migrations:
                cols = await conn.execute(text(f"PRAGMA table_info({table})"))
                existing = {row[1] for row in cols.fetchall()}
                if col not in existing:
                    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"))
