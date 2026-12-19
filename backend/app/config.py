from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "AIMeter"
    app_secret_key: str = "dev-insecure-change-me"
    database_url: str = "postgresql+asyncpg://aimeter:aimeter@127.0.0.1:5432/aimeter"

    litellm_base_url: str = "http://127.0.0.1:4000"
    litellm_master_key: str = ""
    litellm_timeout_seconds: float = 10.0
    litellm_max_retries: int = 2

    cookie_name: str = "aimeter_session"
    csrf_cookie_name: str = "aimeter_csrf"
    csrf_header_name: str = "X-CSRF-Token"
    cookie_secure: bool = False
    session_idle_hours: int = 24
    session_absolute_days: int = 30

    invite_token_ttl_hours: int = 24
    api_token_default_days: int = 90
    api_token_max_days: int = 365
    api_token_max_active_per_user: int = 5

    balance_cache_ttl_seconds: float = 20.0
    enable_in_process_workers: bool = False
    reconcile_interval_seconds: int = 60

    @field_validator("database_url")
    @classmethod
    def require_postgresql(cls, v: str) -> str:
        if not v.startswith(("postgresql+asyncpg://", "postgresql://")):
            raise ValueError("AIMeter only supports PostgreSQL (SQLite is not supported).")
        return v

    @field_validator("litellm_base_url")
    @classmethod
    def strip_trailing_slash(cls, v: str) -> str:
        return v.rstrip("/")


@lru_cache
def get_settings() -> Settings:
    return Settings()
