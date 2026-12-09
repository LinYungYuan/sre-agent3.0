from datetime import UTC, datetime
from uuid import uuid4

import pytest


@pytest.fixture
def records():
    incident_id, alert_id, run_id = uuid4(), uuid4(), uuid4()
    incident = {
        "id": incident_id,
        "title": "GKE memory alert",
        "team_id": uuid4(),
        "project_id": uuid4(),
        "environment_id": uuid4(),
        "service_id": uuid4(),
    }
    alert = {
        "id": alert_id,
        "alert_name": "Pod OOMKilled",
        "provider": "GCP",
        "normalization_status": "NORMALIZED",
        "validation_status": "VALID",
        "alert_state": "FIRING",
        "starts_at": datetime(2026, 12, 8, 5, tzinfo=UTC),
        "observed_at": datetime(2026, 12, 8, 5, 1, tzinfo=UTC),
        "resource": {
            "platform": "gke",
            "project_id": "example-project",
            "location": "asia-east1",
            "cluster_name": "cluster-a",
            "namespace_name": "payments",
            "pod_name": "payment-api-abc",
        },
        "issue": {"kind": "OOM_KILLED"},
        "labels": {},
    }
    return run_id, incident, alert


@pytest.fixture
def context(records):
    from app.workflows.routing import build_context

    run_id, incident, alert = records
    return build_context(run_id, incident, alert)
