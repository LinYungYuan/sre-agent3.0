import asyncio
import json
import time
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from mcp import types

from app.config import Settings
from app.schemas.models import RcaReport
from tests.unit.test_broker import broker_for
from tests.unit.test_jobs import memory_repo
from tests.unit.test_workflow import AgentFixture


def test_live_schema_must_declare_each_bound_parameter(context):
    from app.mcp.policy import BindingProfile, PolicyError, bind

    profile = BindingProfile(
        arguments={
            "project_id": "{project_id}",
            "location": "{location}",
            "cluster_name": "{cluster_name}",
            "namespace": "{namespace_name}",
            "pod_name": "{pod_name}",
        }
    )
    with pytest.raises(PolicyError):
        bind(context, "gke", profile, {}, {"type": "object"})


@pytest.mark.asyncio
async def test_fresh_call_schema_cannot_drop_cached_scope():
    from app.mcp.gateway import Gateway, GatewayError

    class Session:
        count = 0
        called = False

        async def list_tools(self):
            self.count += 1
            schema = (
                {"type": "object", "properties": {"project_id": {"type": "string"}}}
                if self.count == 1
                else {"type": "object", "properties": {}}
            )
            return types.ListToolsResult(
                tools=[types.Tool(name="get_service", input_schema=schema)]
            )

        async def call_tool(self, *args):
            self.called = True
            pytest.fail("schema changed; tools/call is unsafe")

    stub = Session()

    @asynccontextmanager
    async def session(source):
        yield stub

    gateway = Gateway(Settings(_env_file=None))
    gateway.session = session
    await gateway.discover("cloud_run")
    with pytest.raises(GatewayError):
        await gateway.call(
            "cloud_run", "get_service", {"project_id": "example-project"}
        )
    assert not stub.called


@pytest.mark.asyncio
async def test_missing_mcp_auth_fails_before_transport():
    from app.mcp.gateway import Gateway, GatewayError

    gateway = Gateway(
        Settings(_env_file=None, gke_mcp_url="https://fixture.invalid/gke")
    )
    with pytest.raises(GatewayError, match="authorization"):
        async with gateway.session("gke"):
            pytest.fail("must not open unauthenticated session")


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Basic dXNlcjpwYXNz",
        'password="hunter2"',
        '{"password":"hunter2","api_key":"abc123"}',
    ],
)
def test_redaction_handles_header_and_quoted_credentials(text):
    from app.services.evidence import redact

    result = redact({"message": text})["message"]
    assert "dXNlcjpwYXNz" not in result
    assert "hunter2" not in result
    assert "abc123" not in result


@pytest.mark.asyncio
async def test_invalid_normalization_never_waits(records):
    from app.services.repository import PermanentEventError

    records[2]["normalization_status"] = "VALIDATION_FAILED"
    repo, event, _ = memory_repo(records)
    with pytest.raises(PermanentEventError):
        await repo.accept(event)
    assert not repo.jobs


@pytest.mark.asyncio
async def test_backend_prequeued_run_waits_for_classification(records):
    repo, event, _ = memory_repo(records)
    repo.alerts[event.alert_event_id]["normalization_status"] = "UNCLASSIFIED"
    repo.runs[event.rca_run_id] = {
        "incident_id": event.incident_id,
        "alert_event_id": event.alert_event_id,
        "status": "QUEUED",
    }
    await repo.accept(event)
    assert await repo.claim("worker", 60) is None


def test_sparse_internal_scope_is_rejected_before_queries(records):
    from app.workflows.routing import ContextError, build_context

    run, incident, alert = records
    incident["project_id"] = None
    incident["environment_id"] = None
    with pytest.raises(ContextError):
        build_context(run, incident, alert)


@pytest.mark.asyncio
async def test_fixture_mode_does_not_fall_through_to_database(monkeypatch):
    from app.workflows.entry import process

    monkeypatch.setenv("RCA_MODE", "fixture")
    monkeypatch.setenv("MODEL_API_BASE", "https://fixture.invalid/llm")
    monkeypatch.setenv("MODEL_AUTHORIZATION", "synthetic-token")
    monkeypatch.setenv("DATABASE_URL", "postgresql://fixture:fake@127.0.0.1:1/fixture")
    from app.services.repository import PostgresRepository

    async def forbidden(self):
        pytest.fail("fixture mode must never open production DB")

    monkeypatch.setattr(PostgresRepository, "open", forbidden)
    result = await process(
        json.dumps(
            {
                "schema_version": 1,
                "event_type": "rca.requested",
                "rca_run_id": str(uuid4()),
                "incident_id": str(uuid4()),
                "alert_event_id": str(uuid4()),
            }
        )
    )
    assert result["failure_code"] == "VALIDATION_FAILED"


@pytest.mark.asyncio
async def test_missing_event_discriminators_are_poison(records):
    from app.worker import handle_message
    from tests.unit.test_worker import Message

    repo, event, _ = memory_repo(records)
    data = event.model_dump(mode="json")
    del data["schema_version"]
    del data["event_type"]
    await handle_message(Message(json.dumps(data).encode()), repo)
    assert not repo.jobs


@pytest.mark.asyncio
async def test_worker_deadline_keeps_collected_evidence(records):
    from app.worker import run_job
    from app.workflows.investigation import RcaWorkflow

    repo, event, _ = memory_repo(records)
    await repo.accept(event)
    claim = await repo.claim("worker", 60)
    settings = Settings(
        _env_file=None,
        rca_deadline_seconds=1,
        rca_finalization_seconds=0.3,
        agent_finalization_seconds=0.3,
        model_request_timeout_seconds=2,
    )

    def factory(context):
        time.sleep(0.05)
        broker = broker_for(context)
        from app.services.budget import Budget

        broker.settings = settings
        broker.budget = Budget(settings)

        class Runner(AgentFixture):
            async def call(self, name, payload):
                if name == "rca":
                    await asyncio.sleep(2)
                return await super().call(name, payload)

        return RcaWorkflow(broker, Runner(broker), settings)

    await run_job(claim, repo, factory, settings)
    assert repo.reports[event.rca_run_id].result_status == "PARTIAL"
    assert repo.evidence


def test_resolved_snapshot_cannot_confirm_historical_hypothesis(context):
    from app.schemas.models import Hypothesis
    from app.workflows.validation import ReportError, validate_report

    context.alert_state = "RESOLVED"
    broker = broker_for(context)
    evidence = broker.registry.add(
        "infrastructure",
        "https://fixture.invalid/gke",
        "get_k8s_resource",
        {},
        {"ready": True},
    )
    report = RcaReport(
        summary="test",
        result_status="PARTIAL",
        root_cause_status="probable",
        hypotheses=[
            Hypothesis(
                cause="historical failure",
                confidence="medium",
                supporting_evidence_ids=[evidence.id],
            )
        ],
    )
    with pytest.raises(ReportError, match="snapshot"):
        validate_report(report, broker.registry, context)
