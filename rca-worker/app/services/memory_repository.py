"""Non-durable repository for the offline demo; the real worker uses PostgreSQL."""

import asyncio
from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

from app.schemas.models import utcnow
from app.services.budget import reserve_usage
from app.services.repository import (
    TERMINAL,
    Claim,
    LeaseLost,
    PermanentEventError,
    failed_outcome,
)
from app.workflows.routing import build_context


class MemoryRepository:
    def __init__(self, clock=utcnow):
        self.clock = clock
        self.incidents, self.alerts, self.associations = {}, {}, set()
        self.runs, self.jobs, self.reports, self.evidence = {}, {}, {}, {}
        self.attempts = []
        self.lock = asyncio.Lock()

    def seed(self, incident, alert):
        self.incidents[incident["id"]] = deepcopy(incident)
        self.alerts[alert["id"]] = deepcopy(alert)
        self.associations.add((incident["id"], alert["id"]))

    async def accept(self, event):
        async with self.lock:
            if (event.incident_id, event.alert_event_id) not in self.associations:
                raise PermanentEventError("incident/alert association not found")
            alert = self.alerts[event.alert_event_id]
            if alert.get("normalization_status") == "VALIDATION_FAILED" or (
                alert.get("provider") not in {"GCP", None}
                or alert.get("validation_status", "VALID") != "VALID"
            ):
                raise PermanentEventError("alert is not valid GCP input")
            ready = (
                alert.get("provider") == "GCP"
                and alert.get("normalization_status") == "NORMALIZED"
            )
            run = self.runs.setdefault(
                event.rca_run_id,
                {
                    "incident_id": event.incident_id,
                    "alert_event_id": event.alert_event_id,
                    "status": "QUEUED" if ready else "WAITING_FOR_CLASSIFICATION",
                },
            )
            if (
                run["incident_id"] != event.incident_id
                or run["alert_event_id"] != event.alert_event_id
            ):
                raise PermanentEventError("run ID conflict")
            if run["status"] in TERMINAL:
                return run["status"]
            if ready and run["status"] == "WAITING_FOR_CLASSIFICATION":
                run["status"] = "QUEUED"
            if not ready and run["status"] == "QUEUED":
                run["status"] = "WAITING_FOR_CLASSIFICATION"
            self.jobs.setdefault(
                event.rca_run_id,
                {
                    "id": uuid4(),
                    "rca_run_id": event.rca_run_id,
                    "status": "QUEUED",
                    "attempt_count": 0,
                    "available_at": self.clock(),
                    "lease_owner": None,
                    "lease_expires_at": None,
                },
            )
            return run["status"]

    async def claim(self, owner, lease_seconds, *, run_id=None):
        async with self.lock:
            for candidate_id, job in self.jobs.items():
                if run_id is not None and candidate_id != run_id:
                    continue
                run = self.runs[candidate_id]
                if (
                    run["status"] not in {"QUEUED", "RUNNING"}
                    or job["available_at"] > self.clock()
                ):
                    continue
                if (
                    job["status"] == "RUNNING"
                    and job["lease_expires_at"] > self.clock()
                ):
                    continue
                if job["status"] not in {"QUEUED", "RUNNING"}:
                    continue
                for attempt in self.attempts:
                    if attempt["job_id"] == job["id"] and not attempt["completed_at"]:
                        attempt.update(
                            completed_at=self.clock(), failure_code="DEADLINE_EXCEEDED"
                        )
                if job["attempt_count"] >= 3:
                    self._save(job, failed_outcome("DEADLINE_EXCEEDED"))
                    continue
                job.update(
                    status="RUNNING",
                    attempt_count=job["attempt_count"] + 1,
                    lease_owner=f"{owner}:{uuid4()}",
                    lease_expires_at=self.clock() + timedelta(seconds=lease_seconds),
                )
                job.setdefault("started_at", self.clock())
                run["status"] = "RUNNING"
                self.attempts.append(
                    {
                        "job_id": job["id"],
                        "number": job["attempt_count"],
                        "completed_at": None,
                    }
                )
                return Claim(
                    job["id"],
                    candidate_id,
                    run["incident_id"],
                    run["alert_event_id"],
                    job["lease_owner"],
                    job["attempt_count"],
                    job["lease_expires_at"],
                )
        return None

    def _owned(self, claim):
        job = self.jobs[claim.rca_run_id]
        if (
            job["status"] != "RUNNING"
            or self.runs[claim.rca_run_id]["status"] != "RUNNING"
            or job["lease_owner"] != claim.lease_owner
            or job["lease_expires_at"] <= self.clock()
        ):
            raise LeaseLost("lease expired or held by another worker")
        return job

    async def heartbeat(self, claim, lease_seconds):
        async with self.lock:
            self._owned(claim)["lease_expires_at"] = self.clock() + timedelta(
                seconds=lease_seconds
            )

    async def elapsed_seconds(self, claim):
        async with self.lock:
            return max(
                0, (self.clock() - self._owned(claim)["started_at"]).total_seconds()
            )

    async def reserve_budget(self, claim, kind, agent, source, amount, settings):
        async with self.lock:
            job = self._owned(claim)
            job["budget"] = reserve_usage(
                job.get("budget"), kind, agent, source, amount, settings
            )

    async def load_context(self, claim):
        async with self.lock:
            self._owned(claim)
            return build_context(
                claim.rca_run_id,
                self.incidents[claim.incident_id],
                self.alerts[claim.alert_event_id],
            )

    def _save(self, job, outcome):
        run_id = job["rca_run_id"]
        if any(record.rca_run_id != run_id for record in outcome.evidence):
            raise ValueError("cross-run evidence")
        self.reports[run_id] = outcome.report
        self.evidence.update({record.id: record for record in outcome.evidence})
        self.runs[run_id]["status"] = {
            "COMPLETE": "SUCCEEDED",
            "PARTIAL": "PARTIAL",
            "FAILED": "FAILED",
        }[outcome.report.result_status]
        job.update(
            status="FAILED"
            if outcome.report.result_status == "FAILED"
            else "SUCCEEDED",
            lease_owner=None,
            lease_expires_at=None,
        )
        for attempt in self.attempts:
            if attempt["job_id"] == job["id"] and not attempt["completed_at"]:
                attempt.update(
                    completed_at=self.clock(), failure_code=outcome.failure_code
                )

    async def finish(self, claim, outcome):
        async with self.lock:
            self._save(self._owned(claim), outcome)

    async def fail(self, claim, code, *, retryable, outcome=None):
        async with self.lock:
            job = self._owned(claim)
            if retryable and job["attempt_count"] < 3:
                job.update(
                    status="QUEUED",
                    lease_owner=None,
                    lease_expires_at=None,
                    available_at=self.clock()
                    + timedelta(seconds=min(60, 2**claim.attempt_number)),
                )
                self.runs[claim.rca_run_id]["status"] = "QUEUED"
                for attempt in self.attempts:
                    if attempt["job_id"] == job["id"] and not attempt["completed_at"]:
                        attempt.update(completed_at=self.clock(), failure_code=code)
            else:
                self._save(job, outcome or failed_outcome(code))
