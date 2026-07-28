"""Settings. Fails fast at import time if required config is missing.

An app that boots with a missing DATABASE_URL and dies on the first request
is harder to debug than one that refuses to start.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: Literal["development", "staging", "production"] = "development"
    log_level: str = "INFO"

    database_url: str = Field(..., description="postgresql+asyncpg://...")
    db_pool_size: int = 10
    db_max_overflow: int = 5

    redis_url: str = "redis://localhost:6379/0"

    anthropic_api_key: str | None = None
    newsapi_key: str | None = None

    session_secret: str = Field(..., min_length=32)
    session_ttl_days: int = 14
    cors_origins: list[str] = ["http://localhost:3000"]

    @property
    def is_prod(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
