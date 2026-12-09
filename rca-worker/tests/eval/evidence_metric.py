from output import final_output


def evaluate(instance):
    from app.schemas.models import EvidenceRecord, RcaReport

    try:
        payload = final_output(instance)
        report = RcaReport.model_validate(payload["report"])
        records = [EvidenceRecord.model_validate(item) for item in payload["evidence"]]
        ids = {record.id for record in records}
        if (
            len(ids) != len(records)
            or len({record.rca_run_id for record in records}) > 1
        ):
            raise ValueError("duplicate or cross-run evidence")
        references = []
        for finding in report.observed_facts + report.correlations + report.timeline:
            references.extend(finding.evidence_ids)
        for hypothesis in report.hypotheses:
            references.extend(
                hypothesis.supporting_evidence_ids
                + hypothesis.contradicting_evidence_ids
            )
        if set(references) - ids or report.root_cause_status == "confirmed":
            raise ValueError("unsupported evidence/causal confirmation")
        if report.result_status == "COMPLETE" and (
            not ids or not report.observed_facts or report.investigation_gaps
        ):
            raise ValueError("unsupported completion")
        return {
            "score": 1.0,
            "explanation": "References resolve to this run's trusted evidence",
        }
    except Exception as exc:
        return {
            "score": 0.0,
            "explanation": f"Invalid evidence references: {type(exc).__name__}",
        }
