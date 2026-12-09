from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", case_sensitive=False
    )

    database_url: SecretStr = SecretStr("")
    pubsub_project_id: str = ""
    pubsub_subscription_id: str = "rca-jobs"
    rca_topic_id: str = "rca-jobs"
    pubsub_auto_create: bool = False
    worker_id: str = "rca-worker"
    worker_lease_seconds: int = Field(default=60, ge=10, le=3600)
    worker_poll_seconds: float = Field(default=1, gt=0, le=60)
    worker_concurrency: int = Field(default=2, ge=1, le=32)
    model_provider: str = "OPENAI_COMPATIBLE"
    model_name: str = "dataeco:us.anthropic.claude-sonnet-5"
    model_api_base: str = ""
    model_authorization: SecretStr = SecretStr("")
    model_tls_verify: bool = True
    model_ca_bundle: str | None = None
    model_max_output_tokens: int = Field(default=8192, ge=128, le=65536)
    model_structured_output_mode: str = "TOOL_CALL"
    model_request_timeout_seconds: float = Field(default=60, gt=0)
    mcp_authorization: SecretStr = SecretStr("")
    mcp_tls_verify: bool = True
    mcp_ca_bundle: str | None = None
    mcp_timeout_seconds: float = Field(default=20, gt=0)
    mcp_max_response_bytes: int = Field(default=2097152, ge=1024)
    mcp_max_calls_per_source: int = Field(default=5, ge=1, le=30)
    metrics_mcp_url: str = ""
    trace_mcp_url: str = ""
    log_mcp_url: str = ""
    gke_mcp_url: str = ""
    cloud_run_mcp_url: str = ""
    error_reporting_mcp_url: str = ""
    compute_mcp_url: str = ""
    rca_deadline_seconds: float = Field(default=120, ge=1)
    rca_finalization_seconds: float = Field(default=25, gt=0)
    rca_max_rounds: int = Field(default=3, ge=1, le=3)
    rca_max_tool_calls: int = Field(default=30, ge=1, le=30)
    agent_max_tool_calls: int = Field(default=8, ge=1, le=8)
    agent_max_model_calls: int = Field(default=16, ge=1, le=16)
    agent_max_input_tokens: int = Field(default=750000, ge=256)
    agent_no_progress_limit: int = Field(default=2, ge=1, le=3)
    agent_research_seconds: float = Field(default=90, gt=0)
    agent_finalization_seconds: float = Field(default=25, gt=0)
    agent_batch_queries_enabled: bool = False
    log_level: str = "INFO"
    mcp_bindings_file: str | None = None
    rca_mode: str = "live"

    @model_validator(mode="after")
    def supported_modes(self):
        if self.rca_mode not in {"live", "fixture", "eval"}:
            raise ValueError("RCA_MODE must be live, fixture or eval")
        if self.model_provider != "OPENAI_COMPATIBLE":
            raise ValueError("Phase 1 supports MODEL_PROVIDER=OPENAI_COMPATIBLE")
        if self.model_structured_output_mode != "TOOL_CALL":
            raise ValueError("Phase 1 requires MODEL_STRUCTURED_OUTPUT_MODE=TOOL_CALL")
        return self

    @property
    def sources(self) -> dict[str, str]:
        return {
            "metrics": self.metrics_mcp_url,
            "logging": self.log_mcp_url,
            "trace": self.trace_mcp_url,
            "gke": self.gke_mcp_url,
            "cloud_run": self.cloud_run_mcp_url,
        }
