import asyncio
from dataclasses import dataclass

from pydantic import ValidationError

from app.schemas.models import (
    AgentTask,
    EvidenceRecord,
    InvestigationPlan,
    InvestigationResult,
    RcaReport,
)
from app.services.budget import BudgetExceeded
from app.workflows.routing import route
from app.workflows.validation import (
    ReportError,
    validate_investigation,
    validate_report,
)


@dataclass
class AnalysisOutcome:
    report: RcaReport
    evidence: list[EvidenceRecord]
    failure_code: str | None = None


class RcaWorkflow:
    def __init__(self, broker, runner, settings):
        self.broker, self.runner, self.settings = broker, runner, settings

    async def call(self, name, payload):
        remaining = self.broker.budget.remaining(research=name != "rca")
        if name == "rca":
            remaining = max(
                0, remaining - min(0.1, self.settings.rca_deadline_seconds / 10)
            )
        async with asyncio.timeout(
            min(remaining, self.settings.model_request_timeout_seconds)
        ):
            return await self.runner.call(name, payload)

    async def run(self, context) -> AnalysisOutcome:
        results, gaps = [], []
        candidates = route(context)
        fallback = InvestigationPlan(
            tasks=[
                AgentTask(agent_name=agent, question="調查本次告警的異常與相關證據")
                for agent in candidates
            ]
        )
        plan, failure = fallback, None
        no_progress = 0
        for round_number in range(self.settings.rca_max_rounds):
            if not self.broker.budget.remaining(research=True):
                gaps.append("調查時間預算已耗盡")
                break
            payload = {
                "context": context.model_dump(mode="json"),
                "candidates": candidates,
                "round": round_number + 1,
                "results": [r.model_dump(mode="json") for r in results],
                "evidence": self.broker.registry.for_model(),
                "remaining_seconds": self.broker.budget.remaining(research=True),
            }
            try:
                proposed = InvestigationPlan.model_validate(
                    await self.call("orchestrator", payload)
                )
                names = [task.agent_name for task in proposed.tasks]
                if len(set(names)) != len(names) or set(names) - set(candidates):
                    raise ValueError("invalid dispatch plan")
                if round_number == 0 and not proposed.tasks:
                    raise ValueError("initial investigation cannot be empty")
                plan = proposed
            except Exception:
                gaps.append("Orchestrator 規劃無效或不可用；使用規則路由或停止補查")
                if round_number:
                    break
                plan = fallback
            if not plan.tasks:
                break
            before = len(self.broker.registry.records)

            async def investigate(task, task_payload):
                try:
                    value = await self.call(
                        task.agent_name, {**task_payload, "question": task.question}
                    )
                    result = InvestigationResult.model_validate(value)
                    if result.agent_name != task.agent_name:
                        raise ReportError("investigator identity mismatch")
                    validate_investigation(result, self.broker.registry, context)
                    return result
                except Exception as exc:
                    return InvestigationResult(
                        agent_name=task.agent_name,
                        status="failed",
                        missing_information=[
                            f"{task.agent_name} 調查失敗：{type(exc).__name__}"
                        ],
                    )

            current = await asyncio.gather(
                *(investigate(task, payload) for task in plan.tasks)
            )
            results.extend(current)
            for result in current:
                gaps.extend(result.missing_information)
            no_progress = (
                no_progress + 1 if len(self.broker.registry.records) == before else 0
            )
            if no_progress >= self.settings.agent_no_progress_limit:
                gaps.append("連續調查沒有新增證據，已停止補查")
                break
            if not plan.continue_investigation and all(
                r.status == "completed" and not r.missing_information for r in current
            ):
                break
            candidates = (
                ["infrastructure", "observability"]
                if context.resource.platform in {"gke", "cloud_run"}
                else ["observability"]
            )
            if round_number + 1 == self.settings.rca_max_rounds:
                gaps.append("已達最大調查輪數")
        gaps.extend(
            f"{failure['failure_code']}: {failure['message']}"
            for failure in self.broker.failures
        )
        gaps.extend(self.broker.gaps)
        payload = {
            "context": context.model_dump(mode="json"),
            "results": [r.model_dump(mode="json") for r in results],
            "evidence": self.broker.registry.for_model(),
            "investigation_gaps": list(dict.fromkeys(gaps)),
        }
        try:
            report = RcaReport.model_validate(await self.call("rca", payload))
            report.investigation_gaps = list(
                dict.fromkeys(report.investigation_gaps + gaps)
            )[:80]
            if gaps or any(result.status != "completed" for result in results):
                report.result_status = (
                    "PARTIAL" if self.broker.registry.records else "FAILED"
                )
            # Phase 1 does not collect business metrics.
            report.business_impact = "未知（本次未蒐集業務影響指標）"
            validate_report(report, self.broker.registry, context)
            if not self.broker.registry.records and self.broker.failures:
                failure = self.broker.failures[-1]["failure_code"]
        except Exception as exc:
            if isinstance(exc, ReportError):
                failure = exc.code
            elif isinstance(exc, (TimeoutError, BudgetExceeded)):
                failure = "ANALYSIS_TIMEOUT"
            elif isinstance(exc, ValidationError):
                failure = "ANALYSIS_SCHEMA_INVALID"
            else:
                failure = "ANALYSIS_FAILED"
            report = RcaReport(
                summary="調查未能完成根因判定；已保留取得的證據，請檢查調查缺口。",
                result_status="PARTIAL" if self.broker.registry.records else "FAILED",
                investigation_gaps=list(
                    dict.fromkeys([*gaps, f"RCA 分析未完成：{failure}"])
                )[:80],
            )
        return AnalysisOutcome(
            report, list(self.broker.registry.records.values()), failure
        )
