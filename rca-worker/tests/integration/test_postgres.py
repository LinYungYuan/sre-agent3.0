import asyncio
import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.types.json import Jsonb

from app.schemas.models import RcaReport
from app.services.repository import LeaseLost, PostgresRepository
from app.workflows.investigation import AnalysisOutcome


@pytest_asyncio.fixture(loop_scope="function")
async def postgres(records):
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip(
            "TEST_DATABASE_URL not configured; no real PostgreSQL check performed"
        )
    if not conninfo_to_dict(dsn).get("dbname", "").endswith("_test"):
        raise RuntimeError(
            "TEST_DATABASE_URL must name a dedicated database ending in _test"
        )
    schema = "rca_test_" + uuid4().hex[:12]
    baseline = (
        Path(__file__).resolve().parents[3]
        / "fresh-database-two-baseline-migrations-dbo.sql"
    ).read_text(encoding="utf-8-sig")
    body = baseline.split("-- Backend 0001_backend_baseline", 1)[1].split(
        "SELECT version_num AS backend_version", 1
    )[0]
    body = (
        body.replace("BEGIN;", "")
        .replace("COMMIT;", "")
        .replace("CREATE EXTENSION IF NOT EXISTS pgcrypto;", "")
        .replace(
            "SET LOCAL search_path TO dbo, pg_catalog;",
            f"SET LOCAL search_path TO {schema}, pg_catalog;",
        )
    )
    repository = PostgresRepository(dsn, schema=schema)
    run_id, incident, alert = records
    from app.schemas.models import RcaRequested

    event = RcaRequested(
        rca_run_id=run_id, incident_id=incident["id"], alert_event_id=alert["id"]
    )
    connection = await psycopg.AsyncConnection.connect(dsn)
    try:
        async with connection.transaction():
            await connection.execute(
                sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema))
            )
            await connection.execute(body, prepare=False)
            delivery = uuid4()
            await connection.execute(
                repository.query(
                    "INSERT INTO {s}.webhook_deliveries(id,received_at,body_hash,raw_body,raw_payload,status) VALUES (%s,now(),%s,%s,%s,%s)"
                ),
                (delivery, "fixture", b"{}", Jsonb({}), "PROCESSED"),
            )
            await connection.execute(
                repository.query(
                    "INSERT INTO {s}.alert_events(id,observed_at,delivery_id,fingerprint,alert_state,starts_at,raw_payload,provider,resource,issue,normalization_status) VALUES (%s,now(),%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                ),
                (
                    alert["id"],
                    delivery,
                    "fixture",
                    "FIRING",
                    alert["starts_at"],
                    Jsonb({}),
                    "GCP",
                    Jsonb(alert["resource"]),
                    Jsonb(alert["issue"]),
                    "NORMALIZED",
                ),
            )
            await connection.execute(
                repository.query(
                    "INSERT INTO {s}.incidents(id,identity_key,title,severity,status,alert_state,opened_at) VALUES (%s,%s,%s,%s,%s,%s,now())"
                ),
                (
                    incident["id"],
                    str(incident["id"]),
                    incident["title"],
                    "SEV1",
                    "OPEN",
                    "FIRING",
                ),
            )
            await connection.execute(
                repository.query(
                    "INSERT INTO {s}.incident_alerts(incident_id,alert_event_id) VALUES (%s,%s)"
                ),
                (incident["id"], alert["id"]),
            )
        await repository.open()
        yield repository, event
    finally:
        await repository.close()
        await connection.rollback()
        async with connection.transaction():
            await connection.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                    sql.Identifier(schema)
                )
            )
        await connection.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_postgres_duplicate_accept_and_single_claim(postgres):
    repo, event = postgres
    await asyncio.gather(repo.accept(event), repo.accept(event))
    claims = await asyncio.gather(repo.claim("a", 60), repo.claim("b", 60))
    assert sum(claim is not None for claim in claims) == 1
    claim = next(item for item in claims if item)
    context = await repo.load_context(claim)
    assert context.resource.project_id == "example-project"
    from app.config import Settings
    from app.services.budget import BudgetExceeded

    for _ in range(5):
        await repo.reserve_budget(
            claim, "tool", "infrastructure", "gke", 0, Settings(_env_file=None)
        )
    with pytest.raises(BudgetExceeded):
        await repo.reserve_budget(
            claim, "tool", "infrastructure", "gke", 0, Settings(_env_file=None)
        )
    await repo.finish(
        claim,
        AnalysisOutcome(RcaReport(summary="證據不足", result_status="PARTIAL"), []),
    )
    assert (await repo.status(event.rca_run_id))["status"] == "PARTIAL"


@pytest.mark.asyncio(loop_scope="function")
async def test_postgres_reclaimed_lease_fences_old_worker(postgres):
    repo, event = postgres
    await repo.accept(event)
    old = await repo.claim("old", 60)
    async with repo.pool.connection() as conn:
        await conn.execute(
            repo.query(
                "UPDATE {s}.worker_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s"
            ),
            (old.job_id,),
        )
    new = await repo.claim("new", 60)
    outcome = AnalysisOutcome(
        RcaReport(summary="證據不足", result_status="PARTIAL"), []
    )
    with pytest.raises(LeaseLost):
        await repo.finish(old, outcome)
    await repo.finish(new, outcome)
    assert (await repo.status(event.rca_run_id))["report"]["result_status"] == "PARTIAL"


@pytest.mark.asyncio(loop_scope="function")
async def test_postgres_third_expired_attempt_is_terminal(postgres):
    repo, event = postgres
    await repo.accept(event)
    for _ in range(3):
        claim = await repo.claim("worker", 10)
        async with repo.pool.connection() as conn:
            await conn.execute(
                repo.query(
                    "UPDATE {s}.worker_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s"
                ),
                (claim.job_id,),
            )
    assert await repo.claim("worker", 10) is None
    assert (await repo.status(event.rca_run_id))["status"] == "FAILED"
