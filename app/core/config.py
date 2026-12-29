from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_BACKEND_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_BACKEND_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Literal["development", "staging", "production"] = "development"
    frontend_url: str = "http://localhost:8080"
    backend_url: str = "http://localhost:8000"
    api_prefix: str = "/api/v1"

    database_url: str

    session_secret: str = "dev-only-change-me"
    access_token_minutes: int = 60
    refresh_token_days: int = 30

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/api/v1/auth/google/callback"

    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = "fanecto-private"
    r2_public_bucket_name: str = "fanecto-public"
    r2_public_base_url: str = ""
    r2_endpoint_url: str = ""

    chat_media_screening_enabled: bool = False
    chat_whisper_path: str = ""
    rent_checkout: Literal["auto", "disabled", "mock", "paystack_test", "paystack_live"] = "auto"
    payout_test_enabled: bool = False
    payout_live_enabled: bool = False
    payment_provider: str = ""
    payment_secret_key: str = ""
    payment_public_key: str = ""
    payment_webhook_secret: str = ""

    push_enabled: bool = False
    push_vapid_public_key: str = ""
    push_vapid_private_key: str = ""
    push_vapid_subject: str = "mailto:support@fanecto.com"

    email_enabled: bool = False
    email_transactional_enabled: bool = True
    email_test_events: bool = False
    email_provider: str = ""
    email_api_key: str = ""
    email_from: str = "Fanecto <noreply@fanecto.com>"

    rental_fee_rate: float = Field(default=0.05, ge=0.05, le=0.05)
    inspection_platform_rate: float = Field(default=0.20, ge=0.20, le=0.20)
    roommate_connection_fee_ngn: int = 3000
    transport_split_policy: Literal["include_in_split", "pass_through_inspector"] = "include_in_split"

    cors_origins: list[str] = Field(default_factory=list)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors(cls, v: object) -> list[str]:
        if not v:
            return []
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        if isinstance(v, list):
            return v
        return []

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def effective_cors_origins(self) -> list[str]:
        if self.cors_origins:
            return self.cors_origins
        return [self.frontend_url]

    @model_validator(mode="after")
    def check_sqlite_usage(self):
        if self.database_url.startswith("sqlite") and self.is_production:
            raise ValueError("Unsafe SQLite usage in production environment.")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()

