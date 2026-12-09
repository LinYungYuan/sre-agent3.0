from output import final_output


def evaluate(instance):
    from app.schemas.models import RcaReport

    try:
        RcaReport.model_validate(final_output(instance)["report"])
        return {"score": 1.0, "explanation": "Report matches the Pydantic RCA schema"}
    except Exception as exc:
        return {"score": 0.0, "explanation": f"Invalid report: {type(exc).__name__}"}
