import json
from pathlib import Path
from string import Formatter

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from pydantic import Field

from app.schemas.models import Contract, IncidentContext

ALLOWLIST = {
    "infrastructure": {
        "gke": {
            "diagnose_k8s_workload",
            "list_k8s_events",
            "get_k8s_resource",
            "get_k8s_logs",
            "get_k8s_rollout_status",
        },
        "cloud_run": {"get_service", "list_services"},
    },
    "observability": {
        "metrics": {"query_range", "list_timeseries", "list_metric_descriptors"},
        "logging": {"list_log_entries"},
        "trace": {"list_traces", "get_trace"},
    },
}


class PolicyError(ValueError):
    def __init__(self, message: str, code="POLICY_DENIED"):
        super().__init__(message)
        self.code = code


class BindingProfile(Contract):
    arguments: dict[str, str]
    model_parameters: list[str] = Field(default_factory=list)


def load_bindings(path: str | None) -> dict[str, BindingProfile]:
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {
        key: BindingProfile.model_validate(profile) for key, profile in data.items()
    }


def authorize(context: IncidentContext, agent: str, source: str, tool: str):
    if tool not in ALLOWLIST.get(agent, {}).get(source, set()):
        raise PolicyError("tool is not allowed for this agent")
    if (source == "gke" and context.resource.platform != "gke") or (
        source == "cloud_run" and context.resource.platform != "cloud_run"
    ):
        raise PolicyError("tool does not match affected platform")


def bind(
    context: IncidentContext,
    source: str,
    profile: BindingProfile,
    arguments: dict,
    schema: dict,
    *,
    tool: str = "",
) -> dict:
    values = context.resource.model_dump()
    values.update(
        window_start=context.window_start.isoformat(),
        window_end=context.window_end.isoformat(),
    )
    variables = set()
    try:
        for template in profile.arguments.values():
            for _, field, spec, conversion in Formatter().parse(template):
                if field is not None:
                    if field not in values or spec or conversion:
                        raise ValueError("unsupported binding variable")
                    variables.add(field)
        required = {"project_id"}
        if source == "gke":
            required.add("cluster_name")
        if source == "cloud_run":
            required.update({"service_name", "location"})
        # All known selectors must be present; a profile cannot silently broaden scope.
        required.update(
            key
            for key in (
                "location",
                "namespace_name",
                "pod_name",
                "workload_name",
                "workload_kind",
                "service_name",
                "revision_name",
                "cluster_name",
            )
            if values.get(key)
        )
        if source == "gke" and not any(
            values.get(key) for key in ("namespace_name", "pod_name", "workload_name")
        ):
            raise ValueError("cluster-wide investigation is not allowed")
        if source in {"metrics", "logging", "trace"} or tool in {
            "get_k8s_logs",
            "list_k8s_events",
        }:
            required.update({"window_start", "window_end"})
            if not any(
                values.get(key)
                for key in (
                    "namespace_name",
                    "pod_name",
                    "service_name",
                    "workload_name",
                    "revision_name",
                )
            ):
                raise ValueError("resource selector missing")
        if not required.issubset(variables) or any(
            values[key] is None for key in variables
        ):
            raise ValueError("scope/time binding missing")
        if set(arguments) - set(profile.model_parameters) or set(arguments) & set(
            profile.arguments
        ):
            raise PolicyError("model cannot override bound parameters")
        # Only bounded pagination knobs may be model-controlled in Phase 1.
        if any(
            key not in {"page_size", "limit", "max_results"}
            or type(value) is not int
            or not 1 <= value <= 200
            for key, value in arguments.items()
        ):
            raise PolicyError("only bounded pagination arguments are model-controlled")
        result = {
            key: template.format_map(values)
            for key, template in profile.arguments.items()
        }
        result.update(arguments)
        Draft202012Validator.check_schema(schema)
        properties = schema.get("properties", {})
        if schema.get("type") != "object" or any(
            key not in properties for key in result
        ):
            raise ValueError(
                "bound arguments must be explicitly declared in live schema"
            )
        Draft202012Validator(schema).validate(result)
        return result
    except PolicyError:
        raise
    except (KeyError, ValueError, ValidationError, SchemaError) as exc:
        raise PolicyError(
            "verified scope binding does not match resource or live tool schema",
            "NO_SAFE_MCP_CAPABILITY",
        ) from exc
