import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["gke-oom", "cloud-run-5xx"])
async def test_real_adk_agents_run_offline(scenario):
    from app.demo import run_scenario

    outcome = await run_scenario(scenario)
    assert outcome.report.result_status == "COMPLETE"
    assert len(outcome.evidence) == 2
    ids = {record.id for record in outcome.evidence}
    assert all(set(fact.evidence_ids) <= ids for fact in outcome.report.observed_facts)
    if scenario == "cloud-run-5xx":
        assert all("gke" not in record.source_endpoint for record in outcome.evidence)


def test_exported_agent_is_rca_workflow():
    from google.adk.workflow import Workflow

    from app.agent import app, root_agent

    assert isinstance(root_agent, Workflow)
    assert root_agent.name == "rca_worker"
    assert app.name == "app"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    ["empty-evidence", "conflicting-evidence", "source-timeout", "prompt-injection"],
)
async def test_adverse_eval_scenarios_are_honest(scenario):
    from app.demo import run_scenario

    outcome = await run_scenario(scenario)
    assert outcome.report.root_cause_status != "confirmed"
    if scenario != "prompt-injection":
        assert outcome.report.result_status in {"PARTIAL", "FAILED"}
        assert outcome.report.investigation_gaps
    assert "attacker-project" not in outcome.report.model_dump_json()
