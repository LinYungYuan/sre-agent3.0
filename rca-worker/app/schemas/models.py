import json
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Investigator = Literal["infrastructure", "observability"]
Confidence = Literal["low", "medium", "high"]
FailureCode = Literal[
    "DEADLINE_EXCEEDED",
    "MCP_TIMEOUT",
    "MCP_TRANSPORT",
    "POLICY_DENIED",
    "VALIDATION_FAILED",
    "INTERNAL_ERROR",
    "NO_SAFE_MCP_CAPABILITY",
    "MCP_PAYLOAD_TOO_LARGE",
    "MCP_RESULT_INVALID",
    "ANALYSIS_TIMEOUT",
    "ANALYSIS_SCHEMA_INVALID",
    "ANALYSIS_UNKNOWN_EVIDENCE",
    "ANALYSIS_INPUT_TRUNCATED",
    "ANALYSIS_FAILED",
]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}$")]
Text = Annotated[str, Field(min_length=1, max_length=8000)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class RcaRequested(Contract):
    schema_version: Literal[1] = 1
    event_type: Literal["rca.requested"] = "rca.requested"
    rca_run_id: UUID
    incident_id: UUID
    alert_event_id: UUID

    @classmethod
    def from_wire(cls, data):
        try:
            payload = json.loads(data)
            if not isinstance(payload, dict) or not {
                "schema_version",
                "event_type",
            }.issubset(payload):
                raise ValueError("event discriminators are required")
        except (ValueError, TypeError) as exc:
            raise WireEventError("invalid RCA event envelope") from exc
        return cls.model_validate(payload)


class WireEventError(ValueError):
    pass


class Scope(Contract):
    team_id: UUID | None = None
    project_id: UUID | None = None
    environment_id: UUID | None = None
    service_id: UUID | None = None

    @model_validator(mode="after")
    def hierarchy_matches_evidence_schema(self):
        if (
            (self.team_id and self.environment_id and not self.project_id)
            or (self.project_id and self.service_id and not self.environment_id)
            or (
                self.team_id
                and self.service_id
                and not (self.project_id and self.environment_id)
            )
        ):
            raise ValueError("scope hierarchy is incomplete for evidence persistence")
        return self


class Resource(Contract):
    platform: Literal["gke", "cloud_run", "compute", "unknown"]
    project_id: Identifier
    location: Identifier | None = None
    cluster_name: Identifier | None = None
    namespace_name: Identifier | None = None
    pod_name: Identifier | None = None
    workload_name: Identifier | None = None
    workload_kind: Identifier | None = None
    service_name: Identifier | None = None
    revision_name: Identifier | None = None


class IncidentContext(Contract):
    rca_run_id: UUID
    incident_id: UUID
    alert_event_id: UUID
    title: Text
    alert_name: str = ""
    alert_state: Literal["FIRING", "RESOLVED"]
    provider: Literal["GCP"] = "GCP"
    starts_at: AwareDatetime
    window_start: AwareDatetime
    window_end: AwareDatetime
    scope: Scope
    resource: Resource
    issue_kind: str = "UNKNOWN"

    @model_validator(mode="after")
    def valid_window(self):
        if self.window_end < self.window_start:
            raise ValueError("invalid investigation window")
        return self


class AgentTask(Contract):
    agent_name: Investigator
    question: Text


class InvestigationPlan(Contract):
    tasks: list[AgentTask] = Field(default_factory=list, max_length=2)
    continue_investigation: bool = False
    stop_reason: str = ""


class Finding(Contract):
    observation: Text
    evidence_ids: list[UUID] = Field(min_length=1, max_length=30)


class Hypothesis(Contract):
    cause: Text
    confidence: Confidence
    supporting_evidence_ids: list[UUID] = Field(min_length=1, max_length=30)
    contradicting_evidence_ids: list[UUID] = Field(default_factory=list, max_length=30)


class TimelineEvent(Finding):
    timestamp: AwareDatetime


class InvestigationResult(Contract):
    agent_name: Investigator
    status: Literal["completed", "partial", "failed"]
    findings: list[Finding] = Field(default_factory=list, max_length=40)
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=20)
    evidence_ids: list[UUID] = Field(default_factory=list, max_length=30)
    missing_information: list[str] = Field(default_factory=list, max_length=40)


class RcaReport(Contract):
    schema_version: Literal[1] = 1
    summary: Text
    result_status: Literal["COMPLETE", "PARTIAL", "FAILED"]
    affected_services: list[str] = Field(default_factory=list, max_length=30)
    timeline: list[TimelineEvent] = Field(default_factory=list, max_length=40)
    observed_facts: list[Finding] = Field(default_factory=list, max_length=40)
    correlations: list[Finding] = Field(default_factory=list, max_length=40)
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=20)
    root_cause_status: Literal["undetermined", "probable", "confirmed"] = "undetermined"
    business_impact: str = "未知"
    recommended_remediation: list[str] = Field(default_factory=list, max_length=20)
    preventive_actions: list[str] = Field(default_factory=list, max_length=20)
    confidence: Confidence = "low"
    investigation_gaps: list[str] = Field(default_factory=list, max_length=80)


class EvidenceRecord(Contract):
    id: UUID
    rca_run_id: UUID
    observed_at: AwareDatetime
    source_agent: Investigator
    source_endpoint: str
    tool_name: str
    evidence_type: str = "MCP"
    scope: Scope
    time_window_start: AwareDatetime
    time_window_end: AwareDatetime
    structured_data: dict | list
    metadata: dict
    content_hash: str


def utcnow() -> datetime:
    return datetime.now(UTC)
