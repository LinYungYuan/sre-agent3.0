import asyncio

import pytest

from app.config import Settings
from app.schemas.models import RcaReport
from tests.unit.test_jobs import memory_repo


class Message:
    def __init__(self, data):
        self.data = data
        self.message_id = "fixture"
        self.actions = []

    def ack(self):
        self.actions.append("ack")

    def nack(self):
        self.actions.append("nack")


@pytest.mark.asyncio
async def test_ack_happens_after_durable_accept(records):
    from app.worker import handle_message

    repo, event, _ = memory_repo(records)
    msg = Message(event.model_dump_json().encode())
    await handle_message(msg, repo)
    assert msg.actions == ["ack"]
    assert len(repo.jobs) == 1


@pytest.mark.asyncio
async def test_poison_is_acked_but_database_failure_nacked(records):
    from app.worker import handle_message

    repo, event, _ = memory_repo(records)
    bad = Message(b'{"schema_version":999}')
    await handle_message(bad, repo)
    assert bad.actions == ["ack"]
    assert not repo.jobs

    class Unavailable:
        async def accept(self, event):
            raise OSError("database unavailable")

    valid = Message(event.model_dump_json().encode())
    await handle_message(valid, Unavailable())
    assert valid.actions == ["nack"]


@pytest.mark.asyncio
async def test_job_finishes_with_atomic_report(records):
    from app.worker import run_job
    from app.workflows.investigation import AnalysisOutcome

    repo, event, _ = memory_repo(records)
    await repo.accept(event)
    claim = await repo.claim("fixture", 60)

    class Workflow:
        async def run(self, context):
            return AnalysisOutcome(
                RcaReport(summary="證據不足", result_status="PARTIAL"), []
            )

    await run_job(claim, repo, lambda context: Workflow(), Settings(_env_file=None))
    assert repo.reports[event.rca_run_id].summary == "證據不足"
    assert repo.jobs[event.rca_run_id]["status"] == "SUCCEEDED"


@pytest.mark.asyncio
async def test_cancel_releases_owned_job_for_retry(records):
    from app.worker import run_job

    repo, event, _ = memory_repo(records)
    await repo.accept(event)
    claim = await repo.claim("fixture", 60)
    entered = asyncio.Event()

    class Waiting:
        async def run(self, context):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(
        run_job(claim, repo, lambda context: Waiting(), Settings(_env_file=None))
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert repo.jobs[event.rca_run_id]["status"] == "QUEUED"
    assert repo.jobs[event.rca_run_id]["lease_owner"] is None


@pytest.mark.asyncio
async def test_missing_scope_fails_without_calling_workflow(records):
    from app.worker import run_job

    records[2]["resource"].pop("project_id")
    repo, event, _ = memory_repo(records)
    await repo.accept(event)
    claim = await repo.claim("fixture", 60)

    def forbidden(context):
        pytest.fail("invalid scope must not reach agents")

    await run_job(claim, repo, forbidden, Settings(_env_file=None))
    assert repo.runs[event.rca_run_id]["status"] == "FAILED"
