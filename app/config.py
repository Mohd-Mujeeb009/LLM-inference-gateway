from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")
    api_keys: str = "gw_demo_key"
    requests_per_minute: int = Field(default=100, gt=0)
    cache_ttl_seconds: int = Field(default=300, gt=0)
    cache_max_entries: int = Field(default=1024, gt=0)
    provider_timeout_seconds: float = Field(default=10.0, gt=0)
    provider_max_inflight: int = Field(default=32, gt=0)
    primary_failure_rate: float = Field(default=0.0, ge=0, le=1)
    primary_latency_ms: int = Field(default=20, ge=0)

    @property
    def valid_api_keys(self) -> set[str]:
        return {key.strip() for key in self.api_keys.split(",") if key.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
