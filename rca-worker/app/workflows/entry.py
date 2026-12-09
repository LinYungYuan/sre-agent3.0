import asyncio

from google.adk.events import Event
from pydantic import ValidationError

from app.config import Settings
from app.schemas.models import RcaRequested
from app.services.evidence import canonical


async def process(node_input):
    from app.services.repository import PermanentEventError, PostgresRepository
    from app.worker import create_workflow, preflight, run_job

    settings = Settings()
    text = (
        node_input
        if isinstance(node_input, str)
        else "".join(part.text for part in node_input.parts or [] if part.text)
    )
    try:
        if settings.rca_mode in {"fixture", "eval"} and text.strip().startswith(
            "fixture:"
        ):
            from app.demo import run_scenario

            scenario = text.strip().split(":", 1)[1]
            if scenario == "all":
                outcomes = await asyncio.gather(
                    *(
                        run_scenario(
                            name,
                            settings=settings,
                            live_model=settings.rca_mode == "eval",
                        )
                        for name in ("gke-oom", "cloud-run-5xx")
                    )
                )
                return {
                    "mode": settings.rca_mode,
                    "results": [
                        {
                            "report": item.report.model_dump(mode="json"),
                            "evidence": [
                                record.model_dump(mode="json")
                                for record in item.evidence
                            ],
                        }
                        for item in outcomes
                    ],
                }
            outcome = await run_scenario(
                scenario, settings=settings, live_model=settings.rca_mode == "eval"
            )
            return {
                "mode": settings.rca_mode,
                "report": outcome.report.model_dump(mode="json"),
                "evidence": [
                    record.model_dump(mode="json") for record in outcome.evidence
                ],
            }
        if settings.rca_mode != "live":
            raise ValueError("fixture/eval modes accept only fixture scenario requests")
        event = RcaRequested.from_wire(text)
        preflight(settings, subscription=False)
        repository = PostgresRepository(settings.database_url.get_secret_value())
        await repository.open()
        try:
            await repository.accept(event)
            claim = await repository.claim(
                settings.worker_id,
                settings.worker_lease_seconds,
                run_id=event.rca_run_id,
            )
            if claim:
                await run_job(
                    claim,
                    repository,
                    lambda context: create_workflow(context, settings),
                    settings,
                )
            return {
                "rca_run_id": str(event.rca_run_id),
                **await repository.status(event.rca_run_id),
            }
        finally:
            await repository.close()
    except (ValidationError, ValueError, PermanentEventError):
        return {
            "status": "error",
            "failure_code": "VALIDATION_FAILED",
            "message": "請提供 v1 rca.requested JSON（rca_run_id、incident_id、alert_event_id），並設定 DB/模型認證；離線測試請設定 RCA_MODE=fixture，輸入 fixture:gke-oom 或 fixture:cloud-run-5xx。",
        }
    except Exception:
        return {
            "status": "error",
            "failure_code": "INTERNAL_ERROR",
            "message": "RCA 執行環境無法完成請求，請檢查 worker 設定與服務連線。",
        }


async def handle_request(node_input):
    result = await process(node_input)
    yield Event(message=canonical(result))
    yield Event(output=result)
