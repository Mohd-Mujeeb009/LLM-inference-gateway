from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_", env_file=".env", extra="ignore", env_ignore_empty=True
    )
    api_keys: str = "gw_demo_key"
    requests_per_minute: int = Field(default=100, gt=0)
    cache_ttl_seconds: int = Field(default=300, gt=0)
    cache_max_entries: int = Field(default=1024, gt=0)
    provider_timeout_seconds: float = Field(default=10.0, gt=0)
    provider_max_inflight: int = Field(default=32, gt=0)
    primary_failure_rate: float = Field(default=0.0, ge=0, le=1)
    primary_latency_ms: int = Field(default=20, ge=0)

    mode: Literal["mock", "real"] = "mock"
    redis_url: SecretStr | None = None
    database_url: SecretStr | None = None
    namespace: str = Field(default="gateway-v2", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    real_model: str = Field(default="gateway-model", min_length=1, max_length=100)
    stream_usage: bool = True
    primary_url: str | None = None
    primary_api_key: SecretStr | None = None
    primary_model: str | None = None
    fallback_url: str | None = None
    fallback_api_key: SecretStr | None = None
    fallback_model: str | None = None

    @model_validator(mode="after")
    def validate_real_mode(self) -> "Settings":
        if not self.valid_api_keys:
            raise ValueError("at least one gateway key is required")
        if self.mode == "real":
            if "gw_demo_key" in self.valid_api_keys or any(
                len(k) < 24 for k in self.valid_api_keys
            ):
                raise ValueError(
                    "real mode requires private gateway keys of at least 24 characters"
                )
            if not (self.primary_url and self.primary_api_key and self.primary_model):
                raise ValueError("real mode requires primary URL, API key and model")
            fallback = (self.fallback_url, self.fallback_api_key, self.fallback_model)
            if any(fallback) and not all(fallback):
                raise ValueError("configure all fallback fields or none")
            for url in (self.primary_url, self.fallback_url):
                if url:
                    parsed = urlsplit(url)
                    if (
                        parsed.scheme != "https"
                        or not parsed.hostname
                        or parsed.username
                        or parsed.password
                        or parsed.query
                        or parsed.fragment
                    ):
                        raise ValueError(
                            "provider URLs must be HTTPS base URLs without credentials"
                        )
        return self

    @property
    def valid_api_keys(self) -> set[str]:
        return {key.strip() for key in self.api_keys.split(",") if key.strip()}


@lru_cache
def get_settings() -> Settings:
    return Settings()
