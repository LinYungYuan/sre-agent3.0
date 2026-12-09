from datetime import timedelta
from uuid import UUID

from pydantic import AwareDatetime, TypeAdapter, ValidationError

from app.schemas.models import IncidentContext, Resource, Scope, utcnow


class ContextError(ValueError):
    pass


def build_context(run_id: UUID, incident: dict, alert: dict) -> IncidentContext:
    if (
        alert.get("provider") != "GCP"
        or alert.get("normalization_status") != "NORMALIZED"
        or alert.get("validation_status", "VALID") != "VALID"
    ):
        raise ContextError("alert is not valid normalized GCP data")
    labels = alert.get("labels") or {}
    resource = dict(alert.get("resource") or {})
    allowed = set(Resource.model_fields)
    resource = {k: v for k, v in resource.items() if k in allowed and v is not None}
    for name in allowed - {"platform"}:
        label_value = labels.get(f"resource.label.{name}")
        if label_value:
            if resource.get(name) and resource[name] != label_value:
                raise ContextError(f"resource conflict: {name}")
            resource[name] = label_value
    platform = {
        "k8s_container": "gke",
        "k8s_pod": "gke",
        "k8s_node": "gke",
        "cloud_run_revision": "cloud_run",
    }.get(labels.get("resource.type"))
    if platform and resource.get("platform") and resource["platform"] != platform:
        raise ContextError("resource conflict: platform")
    resource.setdefault("platform", platform or "unknown")
    try:
        starts = TypeAdapter(AwareDatetime).validate_python(
            alert.get("starts_at") or alert["observed_at"]
        )
        if starts > utcnow() + timedelta(minutes=5):
            raise ContextError("alert start is in the future")
        issue = str((alert.get("issue") or {}).get("kind", "UNKNOWN")).upper()
        name = str(alert.get("alert_name") or "")
        if issue == "UNKNOWN":
            lower = name.lower()
            for token, kind in [
                ("oom", "OOM_KILLED"),
                ("crashloop", "CRASH_LOOP"),
                ("cpu", "CPU_HIGH"),
                ("memory", "MEMORY_HIGH"),
                ("5xx", "HTTP_5XX"),
                ("latency", "LATENCY"),
                ("notready", "NODE_NOT_READY"),
            ]:
                if token in lower:
                    issue = kind
                    break
        return IncidentContext(
            rca_run_id=run_id,
            incident_id=incident["id"],
            alert_event_id=alert["id"],
            title=incident["title"],
            alert_name=name,
            alert_state=alert["alert_state"],
            starts_at=starts,
            window_start=starts - timedelta(minutes=30),
            window_end=min(starts + timedelta(minutes=10), utcnow()),
            scope=Scope(**{k: incident.get(k) for k in Scope.model_fields}),
            resource=Resource(**resource),
            issue_kind=issue,
        )
    except (ValidationError, KeyError, TypeError) as exc:
        raise ContextError("invalid incident resource or timestamp") from exc


def route(context: IncidentContext) -> list[str]:
    if context.resource.platform == "gke" and context.issue_kind in {
        "CRASH_LOOP",
        "NODE_NOT_READY",
    }:
        return ["infrastructure"]
    if context.resource.platform in {"gke", "cloud_run"} and context.issue_kind in {
        "OOM_KILLED",
        "CPU_HIGH",
        "MEMORY_HIGH",
        "HTTP_5XX",
    }:
        return ["infrastructure", "observability"]
    return ["observability"]
