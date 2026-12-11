"""All configuration comes from the environment. Secrets have no defaults that work in live mode."""
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SF_", env_file=".env", extra="ignore")

    mode: Literal["mock", "live"] = "mock"
    database_url: str = "sqlite:///data/shortforge.db"
    auto_migrate: bool = True  # off in deployments: there a run-once step migrates, with a stronger login
    data_dir: Path = Path("data")
    public_url: str = "http://localhost:8080"

    # Required secrets (signing links, audit HMAC). >=32 chars enforced so a placeholder can't ship.
    signing_key: SecretStr
    audit_key: SecretStr
    bootstrap_api_key: SecretStr | None = None  # creates the first tenant on API start

    # LLM gateway
    gateway_url: str = "http://localhost:4000"
    gateway_key: SecretStr = SecretStr("")
    llm_model: str = "marketing-llm"
    judge_model: str = "judge-llm"  # a different provider from the writer, so evals are not self-graded
    llm_price_model: str = "gemini/gemini-flash-latest"  # LiteLLM price-map key used for cost
    llm_job_cap_usd: float = Field(0.50, gt=0)
    llm_timeout_s: float = 120

    # Higgsfield
    higgsfield_url: str = "https://api.higgsfield.ai"
    higgsfield_key: SecretStr = SecretStr("")  # "key_id:key_secret"
    video_model: str = "bytedance/seedance-2.5"
    video_resolution: Literal["480p", "720p", "1080p"] = "720p"
    video_concurrency: int = Field(2, ge=1, le=10)
    video_timeout_s: float = 900

    # Spend limits
    job_max_usd: float = Field(15.0, gt=0)
    tenant_daily_usd: float = Field(50.0, gt=0)
    platform_daily_usd: float = Field(100.0, gt=0)   # all tenants together
    free_pool_daily_usd: float = Field(5.0, ge=0)    # all free-plan tenants together
    compute_usd_per_hour: float = Field(0.10, ge=0)  # assumption: set to your node's real price
    approval_days: int = Field(7, ge=1)              # unapproved plans expire
    max_llm_calls: int = Field(12, ge=3)             # hard stop inside ADK, whatever the graph does

    # Agent swarm (Temporal)
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_api_key: SecretStr = SecretStr("")      # Temporal Cloud
    temporal_tls: bool = False
    swarm_per_worker: int = Field(8, ge=1, le=100)   # agents one worker runs at once
    llm_concurrency: int = Field(16, ge=1, le=500)   # agents calling the LLM at once, whole cluster
    knowledge_days: int = Field(30, ge=1)
    mock_latency_s: float = Field(0, ge=0)           # makes mock models slow, to measure parallelism

    # Guardrails
    injection_action: Literal["flag", "block"] = "flag"

    # Media storage: "local" for one machine, "s3" for many
    storage: Literal["local", "s3"] = "local"
    s3_endpoint: str = ""  # blank = AWS
    s3_bucket: str = "shortforge"
    s3_access_key: SecretStr = SecretStr("")
    s3_secret_key: SecretStr = SecretStr("")
    retention_days: int = Field(30, ge=1)            # media and AI transcripts, then erased

    # Inputs
    max_upload_mb: int = Field(300, ge=1)
    max_fetch_mb: int = Field(200, ge=1)
    max_source_chars: int = 24_000
    whisper_model: str = "base"

    # Worker
    lease_s: int = 60
    max_attempts: int = 3
    poll_s: float = 1.0
    metrics_port: int = 9100
    worker_stages: str = "planning,rendering"        # split to scale AI work and video work apart
    job_max_age_h: int = 24                          # stop retrying a deferred job after this
    shot_give_up_h: float = 2

    # Review page
    review_link_days: int = 14
    pilot_offer: str = "Pilot: 10 shorts, human-approved, delivered in a week. Price on request."

    otlp_endpoint: str = ""  # e.g. http://jaeger:4318 or https://cloud.langfuse.com/api/public/otel
    otlp_headers: SecretStr = SecretStr("")  # "Authorization=Basic xxx"

    @model_validator(mode="after")
    def _check(self):
        for name in ("signing_key", "audit_key"):
            if len(getattr(self, name).get_secret_value()) < 32:
                raise ValueError(f"SF_{name.upper()} must be at least 32 characters")
        if self.mode == "live":
            if ":" not in self.higgsfield_key.get_secret_value():
                raise ValueError("live mode needs SF_HIGGSFIELD_KEY as key_id:key_secret")
            if not self.gateway_key.get_secret_value():
                raise ValueError("live mode needs SF_GATEWAY_KEY")
        return self


@lru_cache
def settings() -> Settings:
    s = Settings()
    s.data_dir.mkdir(parents=True, exist_ok=True)
    return s
