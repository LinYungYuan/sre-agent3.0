import asyncio
import json
from typing import ClassVar

import pytest

from app.config import Settings


class GatewayFixture:
    endpoints: ClassVar = {
        "gke": "https://fixture.invalid/gke",
        "logging": "https://fixture.invalid/logging",
        "metrics": "https://fixture.invalid/metrics",
    }

    def __init__(self, data=None, delay=0):
        self.executions = []
        self.data = (
            data
            if data is not None
            else {"reason": "OOMKilled", "token": "secret-value"}
        )
        self.delay = delay

    async def discover(self, source):
        return {
            "diagnose_k8s_workload": {
                "type": "object",
                "properties": {
                    "project_id": {"type": "string"},
                    "cluster_name": {"type": "string"},
                    "namespace": {"type": "string"},
                    "pod_name": {"type": "string"},
                    "location": {"type": "string"},
                },
                "required": [
                    "project_id",
                    "cluster_name",
                    "namespace",
                    "pod_name",
                    "location",
                ],
                "additionalProperties": False,
            }
        }

    async def call(self, source, tool, arguments):
        self.executions.append((source, tool, arguments))
        await asyncio.sleep(self.delay)
        return self.data


def broker_for(context, gateway=None, **overrides):
    from app.mcp.gateway import EvidenceBroker
    from app.mcp.policy import BindingProfile
    from app.services.budget import Budget
    from app.services.evidence import EvidenceRegistry

    settings = Settings(_env_file=None, **overrides)
    gateway = gateway or GatewayFixture()
    bindings = {
        "gke.diagnose_k8s_workload": BindingProfile(
            arguments={
                "project_id": "{project_id}",
                "cluster_name": "{cluster_name}",
                "namespace": "{namespace_name}",
                "pod_name": "{pod_name}",
                "location": "{location}",
            }
        )
    }
    return EvidenceBroker(
        context,
        gateway,
        EvidenceRegistry(context),
        Budget(settings),
        settings,
        bindings,
    )


@pytest.mark.asyncio
async def test_concurrent_query_has_one_trusted_evidence(context):
    broker = broker_for(context, GatewayFixture(delay=0.02))
    first, second = await asyncio.gather(
        *(
            broker.query("infrastructure", "gke", "diagnose_k8s_workload", {})
            for _ in range(2)
        )
    )
    assert first["evidence_id"] == second["evidence_id"]
    assert len(broker.registry.records) == 1
    assert broker.budget.tool_calls == 1
    assert first["data"]["token"] == "[REDACTED]"
    assert broker.gateway.executions[0][2]["project_id"] == "example-project"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent,source,tool",
    [
        ("orchestrator", "gke", "diagnose_k8s_workload"),
        ("rca", "gke", "diagnose_k8s_workload"),
        ("observability", "gke", "diagnose_k8s_workload"),
        ("infrastructure", "gke", "delete_pod"),
    ],
)
async def test_policy_rejects_unauthorized_tools(context, agent, source, tool):
    broker = broker_for(context)
    result = await broker.query(agent, source, tool, {})
    assert result["failure_code"] == "POLICY_DENIED"
    assert not broker.gateway.executions


@pytest.mark.asyncio
async def test_model_cannot_override_bound_scope(context):
    broker = broker_for(context)
    result = await broker.query(
        "infrastructure",
        "gke",
        "diagnose_k8s_workload",
        {"project_id": "attacker-project"},
    )
    assert result["failure_code"] == "POLICY_DENIED"
    assert not broker.gateway.executions


@pytest.mark.asyncio
async def test_missing_location_does_not_guess(context):
    context.resource.location = None
    broker = broker_for(context)
    result = await broker.query("infrastructure", "gke", "diagnose_k8s_workload", {})
    assert result["failure_code"] == "NO_SAFE_MCP_CAPABILITY"
    assert not broker.gateway.executions


@pytest.mark.asyncio
async def test_live_schema_must_match_binding(context):
    broker = broker_for(context)
    broker.bindings = {}
    result = await broker.query("infrastructure", "gke", "diagnose_k8s_workload", {})
    assert result["failure_code"] == "NO_SAFE_MCP_CAPABILITY"


@pytest.mark.asyncio
async def test_response_size_and_timeout_are_failures(context):
    huge = broker_for(
        context, GatewayFixture({"message": "x" * 3000}), mcp_max_response_bytes=1024
    )
    result = await huge.query("infrastructure", "gke", "diagnose_k8s_workload", {})
    assert result["failure_code"] == "MCP_PAYLOAD_TOO_LARGE"
    assert not huge.registry.records
    slow = broker_for(context, GatewayFixture(delay=0.1), mcp_timeout_seconds=0.01)
    result = await slow.query("infrastructure", "gke", "diagnose_k8s_workload", {})
    assert result["failure_code"] == "MCP_TIMEOUT"
    assert not slow.registry.records


@pytest.mark.asyncio
async def test_budget_is_atomic_across_parallel_queries(context):
    from app.services.budget import Budget, BudgetExceeded

    budget = Budget(
        Settings(_env_file=None, rca_max_tool_calls=2, mcp_max_calls_per_source=2)
    )
    results = await asyncio.gather(
        *(budget.charge_tool("infrastructure", "gke") for _ in range(10)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, BudgetExceeded) for result in results) == 8
    assert budget.tool_calls == 2


@pytest.mark.asyncio
async def test_source_budget_cannot_be_relaxed_by_environment():
    from app.services.budget import Budget, BudgetExceeded

    budget = Budget(Settings(_env_file=None, mcp_max_calls_per_source=30))
    outcomes = await asyncio.gather(
        *(budget.charge_tool("infrastructure", "gke") for _ in range(8)),
        return_exceptions=True,
    )
    assert budget.tool_calls == 5
    assert sum(isinstance(item, BudgetExceeded) for item in outcomes) == 3


@pytest.mark.asyncio
async def test_empty_query_cannot_become_positive_evidence(context):
    broker = broker_for(context, GatewayFixture({"entries": []}))
    result = await broker.query("infrastructure", "gke", "diagnose_k8s_workload", {})
    assert result["status"] == "empty"
    assert not broker.registry.records
    assert broker.gaps


@pytest.mark.asyncio
async def test_profile_cannot_drop_known_location_or_workload(context):
    from app.mcp.policy import BindingProfile

    context.resource.workload_name = "payment-api"
    broker = broker_for(context)
    broker.bindings["gke.diagnose_k8s_workload"] = BindingProfile(
        arguments={
            "project_id": "{project_id}",
            "cluster_name": "{cluster_name}",
            "namespace": "{namespace_name}",
            "pod_name": "{pod_name}",
            "location": "{location}",
        }
    )
    result = await broker.query("infrastructure", "gke", "diagnose_k8s_workload", {})
    assert result["failure_code"] == "NO_SAFE_MCP_CAPABILITY"
    assert not broker.gateway.executions


def test_redaction_removes_authorization_inside_text(context):
    from app.services.evidence import redact

    safe = redact(
        {
            "message": "Authorization: Bearer abc123 token=foo password=hunter2",
            "nested": {"api_key": "secret"},
        }
    )
    assert "abc123" not in json.dumps(safe)
    assert "hunter2" not in json.dumps(safe)
    assert "secret" not in json.dumps(safe)
