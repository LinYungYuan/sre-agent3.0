from app.agents.common import make_agent
from app.schemas.models import InvestigationPlan


def create(model, budget, settings):
    return make_agent("orchestrator", InvestigationPlan, model, [], budget, settings)
