"""Environment-driven application settings for UV EdTech."""

from functools import lru_cache
import logging
import os
from pathlib import Path
import secrets

from dotenv import load_dotenv
from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
load_dotenv(dotenv_path=BACKEND_DIR / ".env", override=False)

logger = logging.getLogger("uv_edtech.config")

DEV_ENVIRONMENTS = {"development", "dev", "local", "test"}
_DEV_EPHEMERAL_OTP_SECRET = secrets.token_hex(32)
_DEV_OTP_WARNING_EMITTED = False


class Settings(BaseSettings):
    """Typed runtime configuration loaded from environment and Backend/.env."""

    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = Field(default="development", alias="APP_ENV")
    app_name: str = Field(default="UV EdTech API", alias="APP_NAME")

    # Explicit CORS origins (comma-separated in env); never wildcard by default.
    cors_allowed_origins_raw: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173",
        alias="CORS_ALLOWED_ORIGINS",
    )

    # Legacy RPG preservation/containment flag
    legacy_rpg_routes_enabled: bool = Field(
        default=True, alias="LEGACY_RPG_ROUTES_ENABLED"
    )
    admin_bootstrap_uids_raw: str = Field(default="", alias="ADMIN_BOOTSTRAP_UIDS")

    # Firebase Auth / Admin SDK
    firebase_credentials_path: str = Field(
        default="service-account.json", alias="FIREBASE_CREDENTIALS_PATH"
    )
    firebase_check_revoked: bool = Field(default=True, alias="FIREBASE_CHECK_REVOKED")

    # Gemini AI
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    gemini_question_model: str = Field(
        default="gemini-2.5-flash", alias="GEMINI_QUESTION_MODEL"
    )
    ai_question_batch_size: int = Field(
        default=5, ge=1, le=10, alias="AI_QUESTION_BATCH_SIZE"
    )
    ai_question_max_per_request: int = Field(
        default=25, ge=1, le=50, alias="AI_QUESTION_MAX_PER_REQUEST"
    )
    ai_question_rate_limit_window_seconds: int = Field(
        default=300, ge=10, le=86400, alias="AI_QUESTION_RATE_LIMIT_WINDOW_SECONDS"
    )
    ai_question_rate_limit_max_calls: int = Field(
        default=10, ge=1, le=100, alias="AI_QUESTION_RATE_LIMIT_MAX_CALLS"
    )

    # Email OTP (Gmail SMTP)
    email_provider: str = Field(default="gmail_smtp", alias="EMAIL_PROVIDER")
    smtp_host: str = Field(default="smtp.gmail.com", alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_username: str = Field(default="", alias="SMTP_USERNAME")
    smtp_password: str = Field(default="", alias="SMTP_PASSWORD")
    smtp_from_email: str = Field(default="", alias="SMTP_FROM_EMAIL")
    smtp_timeout_seconds: float = Field(default=15.0, alias="SMTP_TIMEOUT_SECONDS")
    otp_expire_minutes: int = Field(default=10, alias="OTP_EXPIRE_MINUTES")
    otp_resend_cooldown_seconds: int = Field(
        default=60, alias="OTP_RESEND_COOLDOWN_SECONDS"
    )
    otp_max_attempts: int = Field(default=5, alias="OTP_MAX_ATTEMPTS")
    otp_hmac_secret: str = Field(default="", alias="OTP_HMAC_SECRET")

    # Polar.sh (legacy billing)
    polar_access_token: str = Field(default="", alias="POLAR_ACCESS_TOKEN")
    polar_webhook_secret: str = Field(default="", alias="POLAR_WEBHOOK_SECRET")
    polar_server: str = Field(default="production", alias="POLAR_SERVER")
    polar_success_url: str = Field(
        default="http://localhost:5173/payment-success?checkout_id={CHECKOUT_ID}",
        alias="POLAR_SUCCESS_URL",
    )
    polar_product_premium_tier: str = Field(
        default="", alias="POLAR_PRODUCT_PREMIUM_TIER"
    )
    polar_product_energy_100: str = Field(
        default="", alias="POLAR_PRODUCT_ENERGY_100"
    )
    polar_product_energy_50: str = Field(default="", alias="POLAR_PRODUCT_ENERGY_50")

    # Razorpay (target payment gateway)
    razorpay_key_id: str = Field(default="", alias="RAZORPAY_KEY_ID")
    razorpay_key_secret: str = Field(default="", alias="RAZORPAY_KEY_SECRET")
    razorpay_webhook_secret: str = Field(default="", alias="RAZORPAY_WEBHOOK_SECRET")

    # MongoDB Atlas (supports MONGODB_URI or legacy DATABASE_CONNECTION_STRING)
    mongodb_uri: str = Field(
        default="",
        validation_alias=AliasChoices("MONGODB_URI", "DATABASE_CONNECTION_STRING"),
    )
    mongodb_db_name: str = Field(default="uv_edtech", alias="MONGODB_DB_NAME")
    mongodb_min_pool_size: int = Field(default=5, alias="MONGODB_MIN_POOL_SIZE")
    mongodb_max_pool_size: int = Field(default=50, alias="MONGODB_MAX_POOL_SIZE")
    mongodb_max_idle_time_ms: int = Field(default=60000, alias="MONGODB_MAX_IDLE_TIME_MS")
    mongodb_server_selection_timeout_ms: int = Field(
        default=5000, alias="MONGODB_SERVER_SELECTION_TIMEOUT_MS"
    )
    mongodb_connect_timeout_ms: int = Field(
        default=10000, alias="MONGODB_CONNECT_TIMEOUT_MS"
    )
    mongodb_socket_timeout_ms: int = Field(
        default=20000, alias="MONGODB_SOCKET_TIMEOUT_MS"
    )
    mongodb_tls_enabled: bool = Field(default=True, alias="MONGODB_TLS_ENABLED")

    # Study Hub CMS & Content Pipeline
    cms_upload_dir: str = Field(default="tmp/cms_sources", alias="CMS_UPLOAD_DIR")
    cms_allow_self_approval: bool = Field(
        default=False, alias="CMS_ALLOW_SELF_APPROVAL"
    )

    @model_validator(mode="after")
    def _validate_required_secrets(self) -> "Settings":
        if not self.is_development and not self.otp_hmac_secret.strip():
            raise ValueError(
                "OTP_HMAC_SECRET is required in non-development environments."
            )
        return self

    @property
    def is_development(self) -> bool:
        return self.app_env.strip().lower() in DEV_ENVIRONMENTS

    @property
    def effective_otp_hmac_secret(self) -> str:
        global _DEV_OTP_WARNING_EMITTED
        configured = self.otp_hmac_secret.strip()
        if configured:
            return configured
        if self.is_development:
            if not _DEV_OTP_WARNING_EMITTED:
                logger.warning(
                    "OTP_HMAC_SECRET is not configured; using ephemeral in-memory "
                    "development secret (single-process only: OTP hashes and "
                    "verification tokens invalidate on restart and across multiple workers)."
                )
                _DEV_OTP_WARNING_EMITTED = True
            return _DEV_EPHEMERAL_OTP_SECRET
        raise ValueError("OTP_HMAC_SECRET is required in non-development environments.")

    @property
    def cors_allowed_origins(self) -> list[str]:
        origins = [
            origin.strip()
            for origin in self.cors_allowed_origins_raw.split(",")
            if origin.strip() and origin.strip() != "*"
        ]
        return origins or ["http://localhost:5173", "http://127.0.0.1:5173"]

    @property
    def admin_bootstrap_uids(self) -> set[str]:
        return {
            uid.strip()
            for uid in self.admin_bootstrap_uids_raw.split(",")
            if uid.strip()
        }

    @property
    def resolved_firebase_credentials_path(self) -> Path:
        raw = Path(self.firebase_credentials_path)
        if raw.is_absolute():
            return raw
        return BACKEND_DIR / raw

    @property
    def resolved_cms_upload_dir(self) -> Path:
        raw = Path(self.cms_upload_dir)
        if raw.is_absolute():
            return raw
        return BACKEND_DIR / raw

    @property
    def polar_api_base(self) -> str:
        if self.polar_server.lower() == "sandbox":
            return "https://sandbox-api.polar.sh/v1"
        return "https://api.polar.sh/v1"

    @property
    def polar_product_map(self) -> dict[str, str]:
        return {
            "premium_tier": self.polar_product_premium_tier,
            "energy_pack_100": self.polar_product_energy_100,
            "energy_pack_50": self.polar_product_energy_50,
        }


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance (clear cache in tests when env changes)."""
    return Settings()


def reload_settings() -> Settings:
    """Clear settings cache and re-read environment variables."""
    get_settings.cache_clear()
    # Also ensure process env values from .env are loaded without clobbering overrides
    if os.path.exists(BACKEND_DIR / ".env"):
        load_dotenv(dotenv_path=BACKEND_DIR / ".env", override=False)
    return get_settings()
