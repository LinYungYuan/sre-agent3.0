from datetime import timedelta

from app.schemas.models import utcnow


class ReportError(ValueError):
    def __init__(self, message, code="ANALYSIS_SCHEMA_INVALID"):
        super().__init__(message)
        self.code = code


def validate_references(ids, registry, context):
    for identifier in ids:
        evidence = registry.records.get(identifier)
        if evidence is None or evidence.rca_run_id != context.rca_run_id:
            raise ReportError(
                "unknown or cross-run evidence", "ANALYSIS_UNKNOWN_EVIDENCE"
            )
        if evidence.scope != context.scope:
            raise ReportError("evidence scope mismatch", "POLICY_DENIED")


def validate_investigation(result, registry, context):
    validate_references(result.evidence_ids, registry, context)
    for finding in result.findings:
        validate_references(finding.evidence_ids, registry, context)
    for hypothesis in result.hypotheses:
        validate_references(
            hypothesis.supporting_evidence_ids + hypothesis.contradicting_evidence_ids,
            registry,
            context,
        )


def validate_report(report, registry, context):
    snapshot_only = bool(registry.records) and all(
        record.metadata.get("temporal_kind") != "window"
        for record in registry.records.values()
    )
    if (
        context.alert_state == "RESOLVED"
        and snapshot_only
        and (
            report.root_cause_status != "undetermined"
            or report.result_status == "COMPLETE"
        )
    ):
        raise ReportError(
            "current snapshot cannot establish a resolved incident's historical cause"
        )
    if report.root_cause_status == "confirmed":
        raise ReportError("no trusted causal confirmation rule is registered")
    if report.root_cause_status == "probable" and not report.hypotheses:
        raise ReportError("probable root cause requires an evidence-backed hypothesis")
    allowed_services = {
        value
        for key, value in context.resource.model_dump().items()
        if key
        in {
            "service_name",
            "workload_name",
            "pod_name",
            "namespace_name",
            "cluster_name",
        }
        and value
    }
    if set(report.affected_services) - allowed_services:
        raise ReportError("affected services exceed incident scope", "POLICY_DENIED")
    for finding in report.observed_facts + report.correlations + report.timeline:
        validate_references(finding.evidence_ids, registry, context)
    for hypothesis in report.hypotheses:
        validate_references(
            hypothesis.supporting_evidence_ids + hypothesis.contradicting_evidence_ids,
            registry,
            context,
        )
    for event in report.timeline:
        if all(
            registry.records[identifier].metadata.get("temporal_kind") != "window"
            for identifier in event.evidence_ids
        ):
            raise ReportError(
                "snapshot evidence cannot establish a historical timeline event"
            )
        if event.timestamp < context.window_start or event.timestamp > min(
            utcnow() + timedelta(minutes=5), context.window_end
        ):
            raise ReportError("timeline timestamp outside investigation window")
    if report.result_status == "COMPLETE" and (
        not registry.records or not report.observed_facts or report.investigation_gaps
    ):
        raise ReportError(
            "complete report requires observations without unresolved gaps"
        )
    return report
