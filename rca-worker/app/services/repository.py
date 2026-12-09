from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.schemas.models import RcaReport, RcaRequested, utcnow
from app.services.budget import reserve_usage
from app.services.evidence import canonical
from app.workflows.investigation import AnalysisOutcome
from app.workflows.routing import build_context

TERMINAL = {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}


class PermanentEventError(ValueError):
    pass


class LeaseLost(RuntimeError):
    pass


@dataclass(frozen=True)
class Claim:
    job_id: UUID
    rca_run_id: UUID
    incident_id: UUID
    alert_event_id: UUID
    lease_owner: str
    attempt_number: int
    lease_expires_at: datetime


def failed_outcome(code: str) -> AnalysisOutcome:
    return AnalysisOutcome(
        RcaReport(
            summary="RCA 工作失敗，未完成根因判定。",
            result_status="FAILED",
            investigation_gaps=[code],
        ),
        [],
        code,
    )


class PostgresRepository:
    def __init__(self, dsn: str, *, schema="dbo"):
        self.schema = schema
        self.pool = AsyncConnectionPool(
            dsn, open=False, kwargs={"row_factory": dict_row}, min_size=1, max_size=8
        )

    def query(self, text):
        return sql.SQL(text).format(s=sql.Identifier(self.schema))

    async def open(self):
        await self.pool.open()
        try:
            await self.pool.wait(timeout=15)
        except BaseException:
            await self.pool.close()
            raise

    async def close(self):
        await self.pool.close()

    async def accept(self, event: RcaRequested):
        async with self.pool.connection() as conn:
            row = await (
                await conn.execute(
                    self.query("""
                SELECT a.provider, a.validation_status, a.normalization_status
                FROM {s}.incident_alerts ia JOIN {s}.alert_events a ON a.id=ia.alert_event_id
                WHERE ia.incident_id=%s AND a.id=%s
            """),
                    (event.incident_id, event.alert_event_id),
                )
            ).fetchone()
            if row is None:
                raise PermanentEventError("incident/alert association not found")
            if (
                row["normalization_status"] == "VALIDATION_FAILED"
                or row["validation_status"] != "VALID"
                or row["provider"]
                not in {
                    "GCP",
                    None,
                }
            ):
                raise PermanentEventError("alert is not valid GCP input")
            ready = (
                row["normalization_status"] == "NORMALIZED" and row["provider"] == "GCP"
            )
            initial = "QUEUED" if ready else "WAITING_FOR_CLASSIFICATION"
            await conn.execute(
                self.query("""
                INSERT INTO {s}.rca_runs(id,incident_id,alert_event_id,status)
                VALUES (%s,%s,%s,%s) ON CONFLICT (id) DO NOTHING
            """),
                (event.rca_run_id, event.incident_id, event.alert_event_id, initial),
            )
            run = await (
                await conn.execute(
                    self.query("SELECT * FROM {s}.rca_runs WHERE id=%s FOR UPDATE"),
                    (event.rca_run_id,),
                )
            ).fetchone()
            if (
                run["incident_id"] != event.incident_id
                or run["alert_event_id"] != event.alert_event_id
            ):
                raise PermanentEventError("run ID conflicts with an existing request")
            if run["status"] in TERMINAL:
                return run["status"]
            if ready and run["status"] == "WAITING_FOR_CLASSIFICATION":
                await conn.execute(
                    self.query(
                        "UPDATE {s}.rca_runs SET status='QUEUED', updated_at=clock_timestamp() WHERE id=%s"
                    ),
                    (event.rca_run_id,),
                )
            if not ready and run["status"] == "QUEUED":
                await conn.execute(
                    self.query(
                        "UPDATE {s}.rca_runs SET status='WAITING_FOR_CLASSIFICATION',updated_at=clock_timestamp() WHERE id=%s"
                    ),
                    (event.rca_run_id,),
                )
            await conn.execute(
                self.query("""
                INSERT INTO {s}.worker_jobs(rca_run_id,job_type,payload)
                VALUES (%s,'RCA',%s) ON CONFLICT (rca_run_id,job_type) DO NOTHING
            """),
                (event.rca_run_id, Jsonb(event.model_dump(mode="json"))),
            )
            return "RUNNING" if run["status"] == "RUNNING" else initial

    async def claim(
        self, owner: str, lease_seconds: int, *, run_id=None
    ) -> Claim | None:
        async with self.pool.connection() as conn:
            exhausted = await (
                await conn.execute(
                    self.query("""
                SELECT j.*,r.incident_id,r.alert_event_id FROM {s}.worker_jobs j
                JOIN {s}.rca_runs r ON r.id=j.rca_run_id
                WHERE j.job_type='RCA' AND j.attempt_count>=3
                  AND (%s::uuid IS NULL OR j.rca_run_id=%s)
                  AND r.status IN ('QUEUED','RUNNING')
                  AND (j.status='QUEUED' OR (j.status='RUNNING' AND j.lease_expires_at<=clock_timestamp()))
                LIMIT 16 FOR UPDATE OF j,r SKIP LOCKED
            """),
                    (run_id, run_id),
                )
            ).fetchall()
            for row in exhausted:
                await self._save(conn, row, failed_outcome("DEADLINE_EXCEEDED"))
            row = await (
                await conn.execute(
                    self.query("""
                SELECT j.*,r.incident_id,r.alert_event_id FROM {s}.worker_jobs j
                JOIN {s}.rca_runs r ON r.id=j.rca_run_id
                WHERE j.job_type='RCA' AND r.status IN ('QUEUED','RUNNING')
                  AND (%s::uuid IS NULL OR j.rca_run_id=%s)
                  AND j.attempt_count<3 AND j.available_at<=clock_timestamp()
                  AND (j.status='QUEUED' OR (j.status='RUNNING' AND j.lease_expires_at<=clock_timestamp()))
                ORDER BY j.available_at,j.created_at LIMIT 1 FOR UPDATE OF j,r SKIP LOCKED
            """),
                    (run_id, run_id),
                )
            ).fetchone()
            if row is None:
                return None
            await conn.execute(
                self.query("""
                UPDATE {s}.worker_attempts SET completed_at=clock_timestamp(),failure_code='DEADLINE_EXCEEDED'
                WHERE worker_job_id=%s AND completed_at IS NULL
            """),
                (row["id"],),
            )
            token = f"{owner}:{uuid4()}"
            updated = await (
                await conn.execute(
                    self.query("""
                UPDATE {s}.worker_jobs SET status='RUNNING',attempt_count=attempt_count+1,
                  lease_owner=%s,lease_expires_at=clock_timestamp()+%s*interval '1 second',
                  started_at=COALESCE(started_at,clock_timestamp()),completed_at=NULL,updated_at=clock_timestamp()
                WHERE id=%s RETURNING attempt_count,lease_expires_at
            """),
                    (token, lease_seconds, row["id"]),
                )
            ).fetchone()
            await conn.execute(
                self.query("""
                UPDATE {s}.rca_runs SET status='RUNNING',started_at=COALESCE(started_at,clock_timestamp()),
                  failure_code=NULL,updated_at=clock_timestamp() WHERE id=%s
            """),
                (row["rca_run_id"],),
            )
            await conn.execute(
                self.query(
                    "INSERT INTO {s}.worker_attempts(worker_job_id,attempt_number) VALUES (%s,%s)"
                ),
                (row["id"], updated["attempt_count"]),
            )
            return Claim(
                row["id"],
                row["rca_run_id"],
                row["incident_id"],
                row["alert_event_id"],
                token,
                updated["attempt_count"],
                updated["lease_expires_at"],
            )

    async def _owned(self, conn, claim: Claim):
        row = await (
            await conn.execute(
                self.query("""
            SELECT j.*,r.incident_id,r.alert_event_id FROM {s}.worker_jobs j
            JOIN {s}.rca_runs r ON r.id=j.rca_run_id
            WHERE j.id=%s AND j.rca_run_id=%s AND j.status='RUNNING' AND r.status='RUNNING'
              AND j.lease_owner=%s AND j.lease_expires_at>clock_timestamp()
            FOR UPDATE OF j,r
        """),
                (claim.job_id, claim.rca_run_id, claim.lease_owner),
            )
        ).fetchone()
        if row is None:
            raise LeaseLost("job lease is expired, cancelled or held by another worker")
        return row

    async def status(self, run_id):
        async with self.pool.connection() as conn:
            row = await (
                await conn.execute(
                    self.query(
                        "SELECT r.status,p.report FROM {s}.rca_runs r LEFT JOIN {s}.rca_reports p ON p.rca_run_id=r.id WHERE r.id=%s"
                    ),
                    (run_id,),
                )
            ).fetchone()
            return row or {"status": "NOT_FOUND", "report": None}

    async def heartbeat(self, claim: Claim, lease_seconds: int):
        async with self.pool.connection() as conn:
            await self._owned(conn, claim)
            await conn.execute(
                self.query(
                    "UPDATE {s}.worker_jobs SET lease_expires_at=clock_timestamp()+%s*interval '1 second',updated_at=clock_timestamp() WHERE id=%s"
                ),
                (lease_seconds, claim.job_id),
            )

    async def elapsed_seconds(self, claim):
        async with self.pool.connection() as conn:
            row = await self._owned(conn, claim)
            return max(0, (utcnow() - row["started_at"]).total_seconds())

    async def reserve_budget(self, claim, kind, agent, source, amount, settings):
        async with self.pool.connection() as conn:
            row = await self._owned(conn, claim)
            payload = dict(row["payload"])
            payload["_rca_budget"] = reserve_usage(
                payload.get("_rca_budget"), kind, agent, source, amount, settings
            )
            await conn.execute(
                self.query(
                    "UPDATE {s}.worker_jobs SET payload=%s,updated_at=clock_timestamp() WHERE id=%s"
                ),
                (Jsonb(payload), claim.job_id),
            )

    async def load_context(self, claim: Claim):
        async with self.pool.connection() as conn:
            await self._owned(conn, claim)
            row = await (
                await conn.execute(
                    self.query("""
                SELECT to_jsonb(i) AS incident,to_jsonb(a) AS alert FROM {s}.incidents i
                JOIN {s}.incident_alerts ia ON ia.incident_id=i.id
                JOIN {s}.alert_events a ON a.id=ia.alert_event_id
                WHERE i.id=%s AND a.id=%s
            """),
                    (claim.incident_id, claim.alert_event_id),
                )
            ).fetchone()
            if not row:
                raise PermanentEventError("incident/alert association disappeared")
            return build_context(claim.rca_run_id, row["incident"], row["alert"])

    async def finish(self, claim: Claim, outcome: AnalysisOutcome):
        async with self.pool.connection() as conn:
            row = await self._owned(conn, claim)
            await self._save(conn, row, outcome)

    async def _save(self, conn, row, outcome):
        status = {"COMPLETE": "SUCCEEDED", "PARTIAL": "PARTIAL", "FAILED": "FAILED"}[
            outcome.report.result_status
        ]
        for evidence in outcome.evidence:
            if evidence.rca_run_id != row["rca_run_id"]:
                raise ValueError("cannot persist cross-run evidence")
            await conn.execute(
                self.query("""
                INSERT INTO {s}.evidence_records(id,observed_at,rca_run_id,evidence_type,source_agent,source_endpoint,tool_name,
                  team_id,project_id,environment_id,service_id,time_window_start,time_window_end,structured_data,raw_result,metadata,content_hash)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING
            """),
                (
                    evidence.id,
                    evidence.observed_at,
                    evidence.rca_run_id,
                    evidence.evidence_type,
                    evidence.source_agent,
                    evidence.source_endpoint,
                    evidence.tool_name,
                    evidence.scope.team_id,
                    evidence.scope.project_id,
                    evidence.scope.environment_id,
                    evidence.scope.service_id,
                    evidence.time_window_start,
                    evidence.time_window_end,
                    Jsonb(evidence.structured_data),
                    canonical(evidence.structured_data).encode(),
                    Jsonb(evidence.metadata),
                    evidence.content_hash,
                ),
            )
        await conn.execute(
            self.query("""
            INSERT INTO {s}.rca_reports(rca_run_id,schema_version,version,summary,report,result_status)
            VALUES (%s,1,1,%s,%s,%s)
            ON CONFLICT(rca_run_id) DO UPDATE SET version={s}.rca_reports.version+1,
              summary=excluded.summary,report=excluded.report,result_status=excluded.result_status
        """),
            (
                row["rca_run_id"],
                outcome.report.summary,
                Jsonb(outcome.report.model_dump(mode="json")),
                outcome.report.result_status,
            ),
        )
        await conn.execute(
            self.query(
                "UPDATE {s}.rca_runs SET status=%s,completed_at=clock_timestamp(),updated_at=clock_timestamp(),failure_code=%s WHERE id=%s"
            ),
            (status, outcome.failure_code, row["rca_run_id"]),
        )
        await conn.execute(
            self.query(
                "UPDATE {s}.worker_jobs SET status=%s,completed_at=clock_timestamp(),updated_at=clock_timestamp(),lease_owner=NULL,lease_expires_at=NULL WHERE id=%s"
            ),
            ("FAILED" if status == "FAILED" else "SUCCEEDED", row["id"]),
        )
        await conn.execute(
            self.query(
                "UPDATE {s}.worker_attempts SET completed_at=clock_timestamp(),failure_code=%s WHERE worker_job_id=%s AND completed_at IS NULL"
            ),
            (outcome.failure_code, row["id"]),
        )

    async def fail(self, claim: Claim, code: str, *, retryable: bool, outcome=None):
        async with self.pool.connection() as conn:
            row = await self._owned(conn, claim)
            if retryable and row["attempt_count"] < 3:
                await conn.execute(
                    self.query(
                        "UPDATE {s}.worker_attempts SET completed_at=clock_timestamp(),failure_code=%s WHERE worker_job_id=%s AND attempt_number=%s"
                    ),
                    (code, claim.job_id, claim.attempt_number),
                )
                await conn.execute(
                    self.query(
                        "UPDATE {s}.worker_jobs SET status='QUEUED',available_at=clock_timestamp()+%s*interval '1 second',lease_owner=NULL,lease_expires_at=NULL,updated_at=clock_timestamp() WHERE id=%s"
                    ),
                    (min(60, 2**claim.attempt_number), claim.job_id),
                )
                await conn.execute(
                    self.query(
                        "UPDATE {s}.rca_runs SET status='QUEUED',failure_code=%s,updated_at=clock_timestamp() WHERE id=%s"
                    ),
                    (code, claim.rca_run_id),
                )
            else:
                await self._save(conn, row, outcome or failed_outcome(code))
