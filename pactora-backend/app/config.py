from pydantic_settings import BaseSettings
from typing import List


class Settings(BaseSettings):
    APP_ENV: str = "development"
    SECRET_KEY: str = "dev-secret-key-change-in-production"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    CORS_ORIGINS: str = "http://localhost:3000"

    DATABASE_URL: str = "postgresql+asyncpg://pactora:pactora@localhost:5432/pactora_db"
    REDIS_URL: str = "redis://localhost:6379/0"

    # AI
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_SUGGESTIONS_MODEL: str = "gpt-4o-mini"
    ANTHROPIC_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    LLM_PROVIDER: str = "mock"
    LLM_MODEL: str = ""

    @property
    def active_openai_model(self) -> str:
        return (self.OPENAI_MODEL or self.LLM_MODEL or "gpt-4o-mini").strip()

    @property
    def active_suggestions_model(self) -> str:
        return (self.OPENAI_SUGGESTIONS_MODEL or self.active_openai_model or "gpt-4o-mini").strip()

    # STT
    DEEPGRAM_API_KEY: str = ""
    STT_PROVIDER: str = "mock"

    # Translation & Voice Bridge
    DEEPL_API_KEY: str = ""
    GOOGLE_TRANSLATE_KEY: str = ""
    GOOGLE_TRANSLATE_API_KEY: str = ""
    TRANSLATION_PROVIDER: str = "mock"
    ELEVENLABS_API_KEY: str = ""
    ELEVENLABS_TRANSLATION_ENABLED: bool = False
    ELEVENLABS_VOICE_ID: str = "JBFqnCBsd6RMkjVDRZzb"
    ELEVENLABS_MODEL_ID: str = "eleven_multilingual_v2"

    @property
    def google_translate_api_key(self) -> str:
        return self.GOOGLE_TRANSLATE_API_KEY or self.GOOGLE_TRANSLATE_KEY

    # Meeting
    ZOOM_CLIENT_ID: str = ""
    ZOOM_CLIENT_SECRET: str = ""
    ZOOM_BOT_TOKEN: str = ""
    RECALL_API_KEY: str = ""
    RECALL_REGION: str = "us-west-2"
    RECALL_WEBHOOK_SECRET: str = ""
    PUBLIC_WEBHOOK_BASE_URL: str = ""
    MEETING_PROVIDER: str = "mock"

    # Agent
    AGENT_HEARTBEAT_INTERVAL_SECONDS: int = 10
    AGENT_MAX_RETRIES: int = 5

    # Catch-up
    CATCHUP_DEFAULT_MINUTES: int = 5

    # Recordings Storage
    RECORDINGS_STORAGE_DIR: str = "./recordings"
    RECORDING_RETENTION_DAYS: int = 90

    # Rate Limiting (Redis-backed)
    RATE_LIMIT_ENABLED: bool = True
    TRUSTED_PROXY_IPS: str = "127.0.0.1,::1"
    RATE_LIMIT_LOGIN: str = "5/60"
    RATE_LIMIT_REGISTER: str = "3/60"
    RATE_LIMIT_PASSWORD_RESET: str = "3/900"
    RATE_LIMIT_REFRESH: str = "10/60"
    RATE_LIMIT_API_DEFAULT: str = "100/60"
    RATE_LIMIT_AI_COPILOT: str = "10/60"
    RATE_LIMIT_AI_SUMMARY_MOM: str = "5/60"
    RATE_LIMIT_MCP: str = "60/60"
    RATE_LIMIT_MCP_SENSITIVE: str = "15/60"
    RATE_LIMIT_RECORDING_DOWNLOAD: str = "10/60"
    RATE_LIMIT_WS_CONNECT: str = "20/60"
    RATE_LIMIT_WS_MESSAGE: str = "60/60"
    # Redis outage policies: "local_fallback" | "fail_closed" | "fail_open"
    RATE_LIMIT_REDIS_FAILURE_MODE_AUTH: str = "local_fallback"
    RATE_LIMIT_REDIS_FAILURE_MODE_AI: str = "fail_closed"
    RATE_LIMIT_REDIS_FAILURE_MODE_API: str = "local_fallback"

    # IP Whitelisting & Server Access Control
    IP_WHITELIST_DEFAULT_MODE: str = "DISABLED"  # DISABLED | ADMIN_ONLY | FULL_SERVER
    IP_WHITELIST_EMERGENCY_IPS: str = ""  # Comma-separated IPs/CIDRs for emergency recovery
    IP_WHITELIST_BYPASS_TOKEN: str = ""  # Optional server-side emergency header X-Nexmeet-Recovery-Token
    IP_WHITELIST_PROTECT_PUBLIC_AUTH: bool = False

    # Foul & Abusive Language Detection
    MODERATION_ENABLED: bool = True
    MODERATION_CONFIDENCE_THRESHOLD: float = 0.60
    MODERATION_USE_LLM_CONTEXT: bool = True

    @property
    def emergency_ips_list(self) -> List[str]:
        return [ip.strip() for ip in self.IP_WHITELIST_EMERGENCY_IPS.split(",") if ip.strip()]

    @property
    def trusted_proxies_list(self) -> List[str]:
        return [p.strip() for p in self.TRUSTED_PROXY_IPS.split(",") if p.strip()]

    @property
    def cors_origins_list(self) -> List[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",")]

    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()
