import asyncio
from uuid import uuid4

import pytest

from app.schemas.models import Finding, RcaReport
from tests.unit.test_broker import GatewayFixture, broker_for


class AgentFixture:
    def __init__(self, broker, repeat=False, broken_rca=False):
        self.broker, self.repeat, self.broken_rca = broker, repeat, broken_rca
        self.active = 0
        self.max_active = 0
        self.investigations = []

    async def call(self, name, payload):
        if name == "orchestrator":
            return {
                "tasks": [
                    {"agent_name": agent, "question": "調查資源異常"}
                    for agent in payload["candidates"]
                ],
                "continue_investigation": self.repeat,
            }
        if name == "rca":
            if self.broken_rca:
                raise TimeoutError()
            ids = [str(key) for key in self.broker.registry.records]
            return {
                "summary": "取得 OOM 診斷證據，仍需確認異常前的記憶體變化。",
                "result_status": "PARTIAL",
                "observed_facts": [
                    {"observation": "容器終止原因為 OOMKilled", "evidence_ids": ids}
                ]
                if ids
                else [],
                "investigation_gaps": ["缺少完整歷史指標"],
            }
        self.investigations.append(name)
        self.active += 1
        self.max_active = max(self.active, self.max_active)
        try:
            await asyncio.sleep(0.01)
            result = (
                await self.broker.query(name, "gke", "diagnose_k8s_workload", {})
                if name == "infrastructure"
                else None
            )
            ids = (
                [result["evidence_id"]]
                if result and result["status"] == "success"
                else []
            )
            return {
                "agent_name": name,
                "status": "completed" if ids else "partial",
                "evidence_ids": ids,
                "missing_information": [] if ids else ["資料不足"],
            }
        finally:
            self.active -= 1


@pytest.mark.asyncio
async def test_selected_investigators_run_in_parallel(context):
    from app.workflows.investigation import RcaWorkflow

    broker = broker_for(context)
    runner = AgentFixture(broker)
    outcome = await RcaWorkflow(broker, runner, broker.settings).run(context)
    assert set(runner.investigations) == {"infrastructure", "observability"}
    assert runner.max_active == 2
    assert outcome.report.result_status == "PARTIAL"
    assert len(outcome.evidence) == 1


@pytest.mark.asyncio
async def test_no_progress_stops_without_unbounded_research(context):
    from app.workflows.investigation import RcaWorkflow

    broker = broker_for(context)
    runner = AgentFixture(broker, repeat=True)
    await RcaWorkflow(broker, runner, broker.settings).run(context)
    assert len(runner.investigations) <= 6
    assert broker.budget.tool_calls == 1


@pytest.mark.asyncio
async def test_model_timeout_keeps_usable_evidence(context):
    from app.workflows.investigation import RcaWorkflow

    broker = broker_for(context, GatewayFixture())
    outcome = await RcaWorkflow(
        broker, AgentFixture(broker, broken_rca=True), broker.settings
    ).run(context)
    assert outcome.report.result_status == "PARTIAL"
    assert outcome.report.root_cause_status == "undetermined"
    assert outcome.evidence
    assert outcome.failure_code == "ANALYSIS_TIMEOUT"


@pytest.mark.asyncio
async def test_all_source_timeouts_keep_retryable_failure_code(context):
    from app.workflows.investigation import RcaWorkflow

    broker = broker_for(context, GatewayFixture(delay=0.1), mcp_timeout_seconds=0.001)
    outcome = await RcaWorkflow(broker, AgentFixture(broker), broker.settings).run(
        context
    )
    assert outcome.report.result_status == "FAILED"
    assert outcome.failure_code == "MCP_TIMEOUT"


def test_unknown_evidence_and_cross_run_rejected(context):
    from app.workflows.validation import ReportError, validate_report

    broker = broker_for(context)
    report = RcaReport(
        summary="test",
        result_status="PARTIAL",
        observed_facts=[Finding(observation="invented", evidence_ids=[uuid4()])],
    )
    with pytest.raises(ReportError, match="evidence"):
        validate_report(report, broker.registry, context)


def test_confirmed_requires_a_trusted_causal_rule(context):
    from app.workflows.validation import ReportError, validate_report

    broker = broker_for(context)
    report = RcaReport(
        summary="test", result_status="PARTIAL", root_cause_status="confirmed"
    )
    with pytest.raises(ReportError, match="causal"):
        validate_report(report, broker.registry, context)


def test_model_cannot_expand_affected_services(context):
    from app.workflows.validation import ReportError, validate_report

    broker = broker_for(context)
    with pytest.raises(ReportError, match="scope"):
        validate_report(
            RcaReport(
                summary="test",
                result_status="PARTIAL",
                affected_services=["unrelated-service"],
            ),
            broker.registry,
            context,
        )


@pytest.mark.asyncio
async def test_agents_have_only_their_diagnostic_tools(context):
    from app.agents import build_agents
    from app.services.budget import Budget

    broker = broker_for(context)
    agents = build_agents(broker, Budget(broker.settings), broker.settings)
    assert not agents["orchestrator"].tools
    assert not agents["rca"].tools
    assert agents["infrastructure"].output_schema.__name__ == "InvestigationResult"
    assert agents["observability"].tools
