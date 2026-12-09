from app.agents.common import make_agent
from app.schemas.models import InvestigationResult
from app.tools import make_tools


def create(model, broker, budget, settings):
    return make_agent(
        "infrastructure",
        InvestigationResult,
        model,
        make_tools("infrastructure", broker),
        budget,
        settings,
    )
