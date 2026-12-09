from app.agents.common import make_agent
from app.schemas.models import RcaReport


def create(model, budget, settings):
    return make_agent("rca", RcaReport, model, [], budget, settings)
