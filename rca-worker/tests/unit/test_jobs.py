from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.schemas.models import RcaReport, RcaRequested


def memory_repo(records):
    from app.services.memory_repository import MemoryRepository

    run, incident, alert = records
    now = [datetime(2026, 12, 8, 6, tzinfo=UTC)]
    repo = MemoryRepository(clock=lambda: now[0])
    repo.seed(incident, alert)
    event = RcaRequested(
        rca_run_id=run, incident_id=incident["id"], alert_event_id=alert["id"]
    )
    return repo, event, now


@pytest.mark.asyncio
async def test_redelivery_creates_one_job(records):
    repo, event, _ = memory_repo(records)
    await repo.accept(event)
    await repo.accept(event)
    assert len(repo.jobs) == 1
    first = await repo.claim("worker-a", 60)
    assert first.attempt_number == 1
    assert await repo.claim("worker-b", 60) is None


@pytest.mark.asyncio
async def test_reused_run_id_cannot_switch_incident(records):
    from app.services.repository import PermanentEventError

    repo, event, _ = memory_repo(records)
    await repo.accept(event)
    changed = event.model_copy(update={"incident_id": uuid4()})
    with pytest.raises(PermanentEventError):
        await repo.accept(changed)


@pytest.mark.asyncio
async def test_unclassified_waits_for_explicit_redelivery(records):
    records[2]["normalization_status"] = "UNCLASSIFIED"
    repo, event, _ = memory_repo(records)
    await repo.accept(event)
    assert await repo.claim("worker", 60) is None
    repo.alerts[event.alert_event_id]["normalization_status"] = "NORMALIZED"
    await repo.accept(event)
    assert (await repo.claim("worker", 60)).rca_run_id == event.rca_run_id


@pytest.mark.asyncio
async def test_old_lease_cannot_commit_after_reclaim(records):
    from app.services.repository import LeaseLost
    from app.workflows.investigation import AnalysisOutcome

    repo, event, now = memory_repo(records)
    await repo.accept(event)
    old = await repo.claim("worker-a", 60)
    now[0] += timedelta(seconds=61)
    current = await repo.claim("worker-b", 60)
    assert current.attempt_number == 2
    outcome = AnalysisOutcome(
        RcaReport(summary="證據不足", result_status="PARTIAL"), []
    )
    with pytest.raises(LeaseLost):
        await repo.finish(old, outcome)
    assert not repo.reports
    await repo.finish(current, outcome)
    assert len(repo.reports) == 1
    assert repo.runs[event.rca_run_id]["status"] == "PARTIAL"


@pytest.mark.asyncio
async def test_retry_stops_at_baseline_limit(records):
    repo, event, now = memory_repo(records)
    await repo.accept(event)
    for _ in range(3):
        claim = await repo.claim("worker", 60)
        await repo.fail(claim, "MCP_TRANSPORT", retryable=True)
        now[0] += timedelta(seconds=65)
    assert await repo.claim("worker", 60) is None
    assert repo.runs[event.rca_run_id]["status"] == "FAILED"
    assert repo.reports[event.rca_run_id].result_status == "FAILED"


@pytest.mark.asyncio
async def test_third_expired_attempt_becomes_failed(records):
    repo, event, now = memory_repo(records)
    await repo.accept(event)
    for _ in range(3):
        assert await repo.claim("worker", 10)
        now[0] += timedelta(seconds=11)
    assert await repo.claim("worker", 10) is None
    assert repo.runs[event.rca_run_id]["status"] == "FAILED"
    assert len(repo.attempts) == 3
    assert all(attempt["completed_at"] for attempt in repo.attempts)


@pytest.mark.asyncio
async def test_expired_lease_cannot_be_renewed(records):
    from app.services.repository import LeaseLost

    repo, event, now = memory_repo(records)
    await repo.accept(event)
    claim = await repo.claim("worker", 10)
    now[0] += timedelta(seconds=11)
    with pytest.raises(LeaseLost):
        await repo.heartbeat(claim, 10)


@pytest.mark.asyncio
async def test_retry_keeps_run_budget_and_elapsed_time(records):
    from app.config import Settings
    from app.services.budget import BudgetExceeded

    repo, event, now = memory_repo(records)
    await repo.accept(event)
    first = await repo.claim("worker", 60)
    settings = Settings(_env_file=None)
    for _ in range(5):
        await repo.reserve_budget(first, "tool", "infrastructure", "gke", 0, settings)
    await repo.fail(first, "MCP_TRANSPORT", retryable=True)
    now[0] += timedelta(seconds=65)
    second = await repo.claim("worker", 60)
    assert await repo.elapsed_seconds(second) == 65
    with pytest.raises(BudgetExceeded):
        await repo.reserve_budget(second, "tool", "infrastructure", "gke", 0, settings)
