import argparse
import asyncio
import contextlib
import logging
import signal

from pydantic import ValidationError

from app.config import Settings
from app.schemas.models import RcaRequested, WireEventError
from app.services.repository import LeaseLost, PermanentEventError, PostgresRepository
from app.workflows.routing import ContextError

logger = logging.getLogger(__name__)
RETRYABLE = {
    "DEADLINE_EXCEEDED",
    "MCP_TIMEOUT",
    "MCP_TRANSPORT",
    "INTERNAL_ERROR",
    "ANALYSIS_TIMEOUT",
    "ANALYSIS_FAILED",
}


async def handle_message(message, repository):
    try:
        if len(message.data) > 262144:
            raise PermanentEventError("message exceeds 256 KiB")
        event = RcaRequested.from_wire(message.data)
        await repository.accept(event)
    except (ValidationError, PermanentEventError, WireEventError):
        logger.warning("Rejected RCA message id=%s", message.message_id)
        message.ack()
    except asyncio.CancelledError:
        message.nack()
        raise
    except Exception as exc:
        logger.error("RCA ingestion unavailable: %s", type(exc).__name__)
        message.nack()
    else:
        message.ack()


def create_workflow(context, settings):
    from app.agents import build_agents
    from app.mcp.gateway import EvidenceBroker, Gateway
    from app.mcp.policy import load_bindings
    from app.services.budget import Budget
    from app.services.evidence import EvidenceRegistry
    from app.services.model import AdkAgentRunner
    from app.workflows.investigation import RcaWorkflow

    budget = Budget(settings)
    broker = EvidenceBroker(
        context,
        Gateway(settings),
        EvidenceRegistry(context),
        budget,
        settings,
        load_bindings(settings.mcp_bindings_file),
    )
    return RcaWorkflow(
        broker, AdkAgentRunner(build_agents(broker, budget, settings), budget), settings
    )


async def run_job(claim, repository, workflow_factory, settings):
    async def analyze():
        started = asyncio.get_running_loop().time()
        if hasattr(repository, "elapsed_seconds"):
            started -= await repository.elapsed_seconds(claim)
        async with asyncio.timeout_at(started + settings.rca_deadline_seconds):
            context = await repository.load_context(claim)
            workflow = workflow_factory(context)
            if hasattr(workflow, "broker"):
                workflow.broker.budget.started = started
                if hasattr(repository, "reserve_budget"):

                    async def reserve(kind, agent, source, amount):
                        await repository.reserve_budget(
                            claim, kind, agent, source, amount, settings
                        )

                    workflow.broker.budget.reserver = reserve
            return await workflow.run(context)

    async def renew():
        while True:
            await asyncio.sleep(settings.worker_lease_seconds / 3)
            await repository.heartbeat(claim, settings.worker_lease_seconds)

    analysis, heartbeat = asyncio.create_task(analyze()), asyncio.create_task(renew())
    try:
        done, _ = await asyncio.wait(
            {analysis, heartbeat}, return_when=asyncio.FIRST_COMPLETED
        )
        if heartbeat in done:
            await heartbeat
            raise LeaseLost("heartbeat ended")
        outcome = await analysis
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        if (
            outcome.report.result_status == "FAILED"
            and outcome.failure_code in RETRYABLE
        ):
            await repository.fail(
                claim, outcome.failure_code, retryable=True, outcome=outcome
            )
        else:
            await repository.finish(claim, outcome)
        return outcome
    except LeaseLost:
        logger.warning("Lease lost for run=%s; stopped worker", claim.rca_run_id)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                asyncio.shield(
                    repository.fail(claim, "DEADLINE_EXCEEDED", retryable=True)
                ),
                timeout=5,
            )
        raise
    except (ContextError, PermanentEventError, ValidationError):
        await repository.fail(claim, "VALIDATION_FAILED", retryable=False)
    except Exception as exc:
        code = (
            "DEADLINE_EXCEEDED" if isinstance(exc, TimeoutError) else "INTERNAL_ERROR"
        )
        logger.error(
            "RCA job failed run=%s kind=%s", claim.rca_run_id, type(exc).__name__
        )
        with contextlib.suppress(LeaseLost):
            await repository.fail(claim, code, retryable=True)
    finally:
        analysis.cancel()
        heartbeat.cancel()
        await asyncio.gather(analysis, heartbeat, return_exceptions=True)
    return None


def preflight(settings, *, subscription=True):
    if settings.rca_mode != "live":
        raise ValueError("Worker requires RCA_MODE=live; use rca-demo for fixture mode")
    missing = []
    if not settings.database_url.get_secret_value():
        missing.append("DATABASE_URL")
    if not settings.model_api_base:
        missing.append("MODEL_API_BASE")
    if not settings.model_authorization.get_secret_value():
        missing.append("MODEL_AUTHORIZATION")
    if subscription and not settings.pubsub_project_id:
        missing.append("PUBSUB_PROJECT_ID")
    if missing:
        raise ValueError("Missing required configuration: " + ", ".join(missing))


async def serve(settings, *, once=False):
    from google.cloud import pubsub_v1

    preflight(settings, subscription=not once)
    repository = PostgresRepository(settings.database_url.get_secret_value())
    stop, active, subscriber, future = asyncio.Event(), set(), None, None
    loop = asyncio.get_running_loop()
    await repository.open()
    try:
        if not once:
            subscriber = pubsub_v1.SubscriberClient()
            subscription = settings.pubsub_subscription_id
            if not subscription.startswith("projects/"):
                subscription = subscriber.subscription_path(
                    settings.pubsub_project_id, subscription
                )

            def callback(message):
                pending = asyncio.run_coroutine_threadsafe(
                    handle_message(message, repository), loop
                )
                try:
                    pending.result(timeout=30)
                except Exception:
                    pending.cancel()
                    message.nack()

            future = subscriber.subscribe(
                subscription,
                callback=callback,
                flow_control=pubsub_v1.types.FlowControl(max_messages=16),
            )
            # Streaming pull failures must stop the process, not silently leave a poll-only worker.
            future.add_done_callback(lambda _: loop.call_soon_threadsafe(stop.set))
            for signum in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(signum, stop.set)
                except (NotImplementedError, RuntimeError):
                    pass
        while not stop.is_set():
            active = {task for task in active if not task.done()}
            if len(active) < settings.worker_concurrency:
                claim = await repository.claim(
                    settings.worker_id, settings.worker_lease_seconds
                )
                if claim:
                    task = asyncio.create_task(
                        run_job(
                            claim,
                            repository,
                            lambda context: create_workflow(context, settings),
                            settings,
                        )
                    )
                    active.add(task)
                    if once:
                        await task
                        return
                    continue
                if once:
                    logger.info("No runnable RCA jobs")
                    return
            await asyncio.sleep(settings.worker_poll_seconds)
        if future is not None and future.done():
            future.result()
    finally:
        if future is not None:
            future.cancel()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(future.result, timeout=10)
        if subscriber is not None:
            subscriber.close()
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        await repository.close()


async def discover(settings):
    import json

    from app.mcp.gateway import Gateway

    gateway, results = Gateway(settings), {}
    for source, endpoint in settings.sources.items():
        if endpoint:
            try:
                async with asyncio.timeout(settings.mcp_timeout_seconds):
                    results[source] = await gateway.discover(source)
            except Exception as exc:
                results[source] = {"error": type(exc).__name__}
    print(json.dumps(results, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(
        description="Pub/Sub → durable PostgreSQL jobs → four-agent GCP RCA"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="Process one existing DB job without starting Pub/Sub",
    )
    mode.add_argument(
        "--discover-tools",
        action="store_true",
        help="Read MCP tool schemas; no tools/call requests",
    )
    args = parser.parse_args()
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        asyncio.run(
            discover(settings)
            if args.discover_tools
            else serve(settings, once=args.once)
        )
    except KeyboardInterrupt:
        pass
    except ValueError as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
