from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # ---------- App ----------
    app_name: str = "Self Healing LLM Gateway"
    app_version: str = "0.1.0"
    environment: str = "development"   # development | production
    debug: bool = False
    api_prefix: str = "/v1"

    gateway_api_key: SecretStr = Field(
        default=SecretStr(""),
        description="API key clients must send to access the gateway",
    )

    tenants_file: str = Field(
        default="tenants.json",
        description="JSON file that maps hashed API keys to tenants",
    )

    # ---------- LLM provider keys ----------
    gemini_api_key: SecretStr = Field(default=SecretStr(""))
    openrouter_api_key: SecretStr = Field(default=SecretStr(""))

    # Configured but unfunded: no credit on the account, so it is last in the
    # chain and a 402 or quota error is never retried.
    openai_api_key: SecretStr = Field(default=SecretStr(""))


    pricing_file : str = "pricing.json"

    #------------   Providers Name ------------------
    # The order is the fallback order. Cheap and free tier first, unfunded last.
    provider_names: list[str] = ["gemini", "openrouter", "openai"]

    # Each request class carries its own ordered preference list. Interactive
    # traffic wants the fastest provider first; deferrable traffic can wait, so
    # it goes to the cheapest one first.
    request_class_preferences: dict[str, list[str]] = Field(
        default={
            "interactive": ["gemini", "openrouter", "openai"],
            "deferrable": ["openrouter", "gemini", "openai"],
        },
        description="Provider preference order per request class",
    )

    enable_mock_provider: bool = False

    #----------- logging ----------------------------
    log_json: bool = Field(
        default=False,
        description = "true = JSON log lines , false = readable text"
    )

    log_level: str = Field(
        default = "INFO" , 
        description = "DEBUG , INFO , WARNING , ERROR"
    )


    # ---------- Request limits (guardrails) ----------
    max_messages: int = 50              
    max_request_chars: int = 50_000    

    # ---------- Safety switches ----------
    enable_docs: bool = True            # /docs page
    enable_chaos: bool = False          # chaos switch


    # ---------- Default models (LiteLLM format: "provider/model") ----------
    gemini_model: str = "gemini/gemini-3.1-flash-lite"
    openrouter_model: str = "openrouter/deepseek/deepseek-v4.1-flash"
    openai_model: str = "openai/gpt-6.1-terra"

    provider_timeout_seconds: float = Field(
        default=20.0,
        description="Maximum time for one provider call before ProviderTimeoutError",
    )

    # ---------- Deadlines ----------
    request_deadline_ms: int = Field(
        default=15_000,
        description="Total time one request may take, retries and fallback included. "
        "A caller can shorten it with X-Deadline-Ms.",
    )

    # ---------- Redis ----------
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis for sliding windows, health metrics, and the queue",
    )
    redis_max_connections: int = Field(
        default=20,
        description="One pool for the whole process. A connection per request "
        "leaks sockets under load.",
    )

    # ---------- Health tracking ----------
    health_window_seconds: int = Field(
        default=60,
        description="Only the last N seconds of data count toward provider health",
    )
    health_min_samples: int = Field(
        default=10,
        description="With fewer requests than this, error rate alone cannot trip the breaker",
    )
    error_rate_threshold: float = Field(
        default=0.30,
        description="Error rate above this within the window marks a provider unhealthy",
    )
    p95_latency_threshold_ms: int = Field(
        default=3000,
        description="p95 latency above this marks a provider as degraded",
    )

    # ---------- Circuit breaker ----------
    circuit_failure_threshold: int = Field(
        default=5,
        description="Consecutive failures that move the breaker from closed to open",
    )
    circuit_recovery_timeout_seconds: int = Field(
        default=30,
        description="Time spent in the open state before a half-open probe is allowed",
    )
    circuit_half_open_max_calls: int = Field(
        default=1,
        description="Number of probe calls allowed while half-open",
    )
    circuit_half_open_successes: int = Field(
        default=2,
        description="Successful probes in a row before the breaker closes again",
    )
    circuit_max_cooldown_seconds: int = Field(
        default=300,
        description="Ceiling for the cooldown after repeated failed probes",
    )

    

    max_output_tokens: int = Field(
        default=1024,
        description="Upper limit for max_tokens on every request (protects cost)",
    )

    # ---------- Tenant budgets ----------
    budget_period_seconds: int = Field(
        default=86_400,
        description="Length of the budget window. Fixed length from the epoch, "
        "so every worker agrees where it starts.",
    )
    tenant_default_budget_usd: float = Field(
        default=0.0,
        description="Budget for a tenant that has none in tenants.json. 0 means no limit.",
    )

    # ---------- Hedging ----------
    hedge_enabled: bool = Field(
        default=False,
        description="Allow a caller to hedge a request across two providers with X-Hedge. "
        "Off by default because it roughly doubles provider spend for the requests that use it.",
    )
    hedge_max_providers: int = Field(
        default=2,
        description="How many providers one hedged request may reach.",
    )
    hedge_delay_ms: int = Field(
        default=0,
        description="How long to wait before starting the second call. Zero races them together.",
    )

    # ---------- Streaming ----------
    stream_include_usage: bool = Field(
        default=True,
        description="Ask providers for their own token counts on the final stream chunk. "
        "A provider that does not support it drops the parameter, and the gateway "
        "reports an estimate it labels as one.",
    )

    # ---------- Idempotency ----------
    idempotency_ttl_seconds: int = Field(
        default=86_400,
        description="How long a finished response stays replayable for its key",
    )
    idempotency_in_flight_ttl_seconds: int = Field(
        default=120,
        description="How long one request may hold a key before the claim expires, "
        "so a crashed request cannot block that key forever",
    )

    # ---------- Deferrable queue ----------
    queue_enabled: bool = Field(
        default=True,
        description="Move deferrable work to the queue when every provider is down",
    )
    queue_max_depth: int = Field(default=1000)
    queue_max_age_seconds: int = Field(
        default=900,
        description="Work older than this is dropped with a reason instead of served late",
    )
    queue_poll_seconds: float = Field(default=1.0)
    queue_result_ttl_seconds: int = Field(default=3600)
    queue_claim_idle_ms: int = Field(
        default=30_000,
        description="How long an entry may sit in a consumer's pending list before "
        "another consumer may claim it, which is how a dead worker's job comes back.",
    )
    queue_max_deliveries: int = Field(
        default=3,
        description="Deliveries after which a job goes to the dead letter stream "
        "instead of being reclaimed forever.",
    )

    # ---------- Retry ----------
    max_retries: int = Field(
        default=2,
        description="Maximum retries per provider before falling back to the next one",
    )
    retry_base_delay_seconds: float = Field(
        default=1.0,
        description="Base delay for exponential backoff with jitter",
    )
    retry_max_delay_seconds: float = Field(
        default=8.0,
        description="Ceiling for one backoff wait, so a retry loop cannot stall a request",
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @model_validator(mode="after")
    def _require_gateway_key_in_production(self) -> "Settings":
        if self.environment == "production" and not self.gateway_api_key.get_secret_value():
            raise ValueError("GATEWAY_API_KEY must be set when environment is 'production'")
        return self

    
    @model_validator(mode="after")
    def _no_mock_in_production(self) -> "Settings":

        if self.environment == "production" and self.enable_mock_provider:
            raise ValueError("ENABLE_MOCK_PROVIDER must be false in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
