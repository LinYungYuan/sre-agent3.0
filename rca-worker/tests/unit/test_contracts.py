from datetime import datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError


def test_oom_routes_both_investigators(context):
    from app.workflows.routing import route

    assert route(context) == ["infrastructure", "observability"]
    assert context.resource.project_id == "example-project"
    assert str(context.scope.project_id) != context.resource.project_id
    assert (context.window_end - context.window_start).total_seconds() == 2400


def test_crashloop_starts_infrastructure(records):
    from app.workflows.routing import build_context, route

    run, incident, alert = records
    alert["issue"] = {"kind": "CRASH_LOOP"}
    assert route(build_context(run, incident, alert)) == ["infrastructure"]


def test_cloud_run_preserves_platform(records):
    from app.workflows.routing import build_context, route

    run, incident, alert = records
    alert["resource"] = {
        "platform": "cloud_run",
        "project_id": "example-project",
        "location": "asia-east1",
        "service_name": "payment-api",
    }
    alert["issue"] = {"kind": "HTTP_5XX"}
    ctx = build_context(run, incident, alert)
    assert route(ctx) == ["infrastructure", "observability"]
    assert ctx.resource.cluster_name is None


def test_dotted_labels_are_flat_keys_and_do_not_guess_workload(records):
    from app.workflows.routing import build_context

    run, incident, alert = records
    alert["resource"] = {}
    alert["labels"] = {
        "resource.type": "k8s_container",
        "resource.label.project_id": "example-project",
        "resource.label.namespace_name": "payments",
        "resource.label.pod_name": "payment-api-abc",
    }
    ctx = build_context(run, incident, alert)
    assert ctx.resource.namespace_name == "payments"
    assert ctx.resource.workload_name is None
    assert ctx.resource.location is None


def test_conflicting_project_is_rejected(records):
    from app.workflows.routing import ContextError, build_context

    run, incident, alert = records
    alert["labels"] = {"resource.label.project_id": "other-project"}
    with pytest.raises(ContextError, match="conflict"):
        build_context(run, incident, alert)


@pytest.mark.parametrize(
    "field,value",
    [
        ("provider", "AWS"),
        ("normalization_status", "UNCLASSIFIED"),
        ("validation_status", "VALIDATION_FAILED"),
    ],
)
def test_unusable_alerts_never_enter_investigation(records, field, value):
    from app.workflows.routing import ContextError, build_context

    run, incident, alert = records
    alert[field] = value
    with pytest.raises(ContextError):
        build_context(run, incident, alert)


def test_event_rejects_bad_ids_and_versions():
    from app.schemas.models import RcaRequested

    with pytest.raises(ValidationError):
        RcaRequested(
            schema_version=2,
            event_type="rca.requested",
            rca_run_id="bad",
            incident_id=uuid4(),
            alert_event_id=uuid4(),
        )


def test_context_rejects_naive_time(records):
    from app.workflows.routing import ContextError, build_context

    run, incident, alert = records
    alert["starts_at"] = datetime(2026, 12, 8)
    with pytest.raises((ContextError, ValidationError)):
        build_context(run, incident, alert)
