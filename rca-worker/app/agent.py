from google.adk.apps import App
from google.adk.workflow import Workflow

from app.workflows.entry import handle_request

# Keep the name synchronized with create_params.root_agent_name in the manifest.
root_agent = Workflow(
    name="rca_worker",
    description="Bounded, evidence-based GCP RCA with four specialist ADK agents.",
    edges=[("START", handle_request)],
)

app = App(root_agent=root_agent, name="app")
