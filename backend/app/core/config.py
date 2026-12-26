"""Application settings: the single boundary between the process environment and the app.

Nested env vars use `__` (`POSTGRES__HOST`), and the flat `POSTGRES_HOST` form works
through each sub-model's prefix. Nothing else reads `os.environ`.
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import (
    AliasChoices,
    Field,
    SecretStr,
    computed_field,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

AppEnv = Literal["local", "dev", "staging", "prod"]

# Values that are public (defaults, docs), so never acceptable as a prod secret.
_PLACEHOLDER_SECRETS = {"devpulse", "change-me", "change-me-to-a-long-random-string"}
_MIN_DATASTORE_PASSWORD_LENGTH = 16
_MIN_JWT_SECRET_LENGTH = 32


def _is_weak(value: str, min_len: int) -> bool:
    return value.lower() in _PLACEHOLDER_SECRETS or len(value) < min_len


class APISettings(BaseSettings):
    """HTTP server + CORS configuration."""

    model_config = SettingsConfigDict(env_prefix="API_", extra="ignore")

    host: str = "0.0.0.0"  # noqa: S104  bind to all in container; fronted by Nginx in prod
    port: int = 8000
    v1_prefix: str = "/api/v1"
    # `NoDecode` tells pydantic-settings' env loader NOT to JSON-decode this
    # value. Without it, a comma-separated env var like
    #   API_CORS_ORIGINS=http://localhost:5173,http://localhost:3000
    # would fail JSON parsing inside the env source, BEFORE our validator runs.
    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, v: object) -> object:
        """Accept comma-separated string from env, JSON list, or list from code."""
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            v = v.strip()
            if not v:
                return []
            if v.startswith("["):
                # Allow a JSON list too, for flexibility.
                return json.loads(v)
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v


class SecuritySettings(BaseSettings):
    """JWT + auth secrets. Treat every field here as sensitive."""

    model_config = SettingsConfigDict(env_prefix="SECURITY_", extra="ignore")

    jwt_secret: SecretStr = SecretStr("change-me")
    jwt_algorithm: str = "HS256"
    jwt_access_token_ttl_seconds: int = 60 * 15  # 15 minutes
    jwt_refresh_token_ttl_seconds: int = 60 * 60 * 24 * 30  # 30 days


class PostgresSettings(BaseSettings):
    """Postgres connection parts. We assemble the SQLAlchemy URL ourselves."""

    model_config = SettingsConfigDict(env_prefix="POSTGRES_", extra="ignore")

    host: str = "postgres"
    port: int = 5432
    user: str = "devpulse"
    password: SecretStr = SecretStr("devpulse")
    db: str = "devpulse"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def dsn(self) -> str:
        """SQLAlchemy async DSN. Built from parts so we never log the full URL."""
        pwd = self.password.get_secret_value()
        return f"postgresql+asyncpg://{self.user}:{pwd}@{self.host}:{self.port}/{self.db}"


class RedisSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="REDIS_", extra="ignore")

    host: str = "redis"
    port: int = 6379
    db: int = 0
    # Optional so a bare local Redis (and the test containers) still work. Compose
    # always sets one. Never put it in `url`, which can end up in logs.
    password: SecretStr | None = None

    @field_validator("password", mode="before")
    @classmethod
    def _empty_password_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @computed_field  # type: ignore[prop-decorator]
    @property
    def url(self) -> str:
        """Connection URL without credentials; pass `password` separately."""
        return f"redis://{self.host}:{self.port}/{self.db}"

    def password_value(self) -> str | None:
        return self.password.get_secret_value() if self.password is not None else None


class AISettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ANTHROPIC_", extra="ignore")

    api_key: SecretStr = SecretStr("")
    model: str = "claude-sonnet-4-6"
    # Per-org, per-minute cap shared across triage + postmortem generation:
    # both call the Claude API, so both draw from the same budget.
    rate_limit_per_minute: int = 20
    # The SDK's own default read timeout is 600s, fine for a batch job but not
    # for a request/response HTTP endpoint that's holding a DB session open
    # for the duration. 30s comfortably covers both triage (a short tool
    # call) and postmortem generation (a longer markdown document) without
    # letting a stalled Claude request tie up a connection for minutes.
    request_timeout_seconds: float = 30.0
    # The SDK already retries connection errors / 429 / 5xx with backoff by
    # default; kept explicit (rather than left as an implicit SDK default)
    # so a future SDK upgrade can't silently change our retry behavior.
    max_retries: int = 2


class EmbeddingSettings(BaseSettings):
    """Similar-incident retrieval settings (a local embedding model)."""

    model_config = SettingsConfigDict(env_prefix="EMBEDDINGS_", extra="ignore")

    enabled: bool = False
    embed_model: str = "Qwen/Qwen3-Embedding-0.6B-Q"
    cache_dir: str = ".model-cache"
    top_k: int = 3
    # Cosine similarity floors in [-1, 1]. Provisional until there is real data.
    # min_score: panel floor, see evals/similarity/RESULTS.md for precision and coverage.
    min_score: float = Field(default=0.55, ge=-1.0, le=1.0)
    # prompt_min_score: prompt floor, see evals/similarity/RESULTS.md.
    prompt_min_score: float = Field(default=0.65, ge=-1.0, le=1.0)
    similar_rate_limit_per_minute: int = 60
    ready_wait_seconds: float = 600.0
    reconcile_batch_size: int = 100
    reconcile_max_per_run: int = 1000
    reconcile_time_budget_seconds: int = Field(default=240, gt=0)

    @model_validator(mode="after")
    def _prompt_threshold_not_below_panel(self) -> EmbeddingSettings:
        if self.prompt_min_score < self.min_score:
            raise ValueError("prompt_min_score must be >= min_score")
        return self


class ObservabilitySettings(BaseSettings):
    """Metrics, tracing and error reporting. Everything optional is off by default."""

    model_config = SettingsConfigDict(env_prefix="OBSERVABILITY_", extra="ignore")

    metrics_enabled: bool = True
    worker_metrics_port: int = 9101
    # These two use the names the OpenTelemetry and Sentry SDKs already read.
    otel_endpoint: str | None = Field(
        default=None, validation_alias=AliasChoices("OTEL_EXPORTER_OTLP_ENDPOINT")
    )
    otel_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    sentry_dsn: SecretStr | None = Field(default=None, validation_alias=AliasChoices("SENTRY_DSN"))

    @field_validator("otel_endpoint", "sentry_dsn", mode="before")
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        return None if value == "" else value


class Settings(BaseSettings):
    """Root application settings.

    Loads from process environment and `.env` (local dev convenience).
    Sub-models are constructed independently so each can pick up its own
    prefixed env vars without nested `__` delimiters in env files.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: AppEnv = "local"
    app_name: str = "devpulse"
    app_debug: bool = False
    app_log_level: str = "INFO"

    # Sub-configs. default_factory because Pydantic v2 wants explicit factories
    # for mutable defaults.
    api: APISettings = Field(default_factory=APISettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    postgres: PostgresSettings = Field(default_factory=PostgresSettings)
    redis: RedisSettings = Field(default_factory=RedisSettings)
    ai: AISettings = Field(default_factory=AISettings)
    embeddings: EmbeddingSettings = Field(default_factory=EmbeddingSettings)
    observability: ObservabilitySettings = Field(default_factory=ObservabilitySettings)

    @property
    def is_production(self) -> bool:
        return self.app_env == "prod"

    @model_validator(mode="after")
    def _reject_placeholder_jwt_secret_in_prod(self) -> Settings:
        """Refuse to start in prod with a weak or placeholder JWT secret.

        The defaults and the `.env.example` placeholder are public, so anyone who
        has read the repo could forge access tokens against a deployment that
        forgot to override them.
        """
        if self.is_production and _is_weak(
            self.security.jwt_secret.get_secret_value(), _MIN_JWT_SECRET_LENGTH
        ):
            raise ValueError(
                "SECURITY_JWT_SECRET must be set to a real random value of at "
                f"least {_MIN_JWT_SECRET_LENGTH} characters when APP_ENV=prod. "
                "Refusing to start with the default/placeholder secret."
            )
        return self

    @model_validator(mode="after")
    def _reject_weak_datastore_passwords_in_prod(self) -> Settings:
        """Refuse to start in prod with a missing, placeholder or short Redis/Postgres password.

        Compose defaults both to `devpulse` for local use. The messages name the
        variable only, never its value.
        """
        if not self.is_production:
            return self
        for name, secret in (
            ("REDIS_PASSWORD", self.redis.password),
            ("POSTGRES_PASSWORD", self.postgres.password),
        ):
            value = secret.get_secret_value() if secret is not None else ""
            if _is_weak(value, _MIN_DATASTORE_PASSWORD_LENGTH):
                raise ValueError(
                    f"{name} must be set to a random value of at least "
                    f"{_MIN_DATASTORE_PASSWORD_LENGTH} characters when APP_ENV=prod; "
                    "refusing to start with a missing or placeholder password."
                )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings accessor.

    Settings are immutable per process; caching avoids re-parsing env on every
    call. Tests can clear the cache with `get_settings.cache_clear()`.
    """
    return Settings()
