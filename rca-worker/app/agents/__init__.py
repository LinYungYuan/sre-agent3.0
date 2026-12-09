from app.agents import infrastructure, observability, orchestrator, rca
from app.services.model import build_model


def build_agents(broker, budget, settings, model=None):
    model = model if model is not None else build_model(settings)
    return {
        "orchestrator": orchestrator.create(model, budget, settings),
        "infrastructure": infrastructure.create(model, broker, budget, settings),
        "observability": observability.create(model, broker, budget, settings),
        "rca": rca.create(model, budget, settings),
    }
