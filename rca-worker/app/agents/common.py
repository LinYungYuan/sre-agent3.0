import json
from pathlib import Path

from google.adk.agents import LlmAgent
from google.genai import types


def make_agent(name, schema, model, tools, budget, settings):
    async def before_model(callback_context, llm_request):
        def serialize(value):
            return (
                value.model_json_schema()
                if isinstance(value, type) and hasattr(value, "model_json_schema")
                else str(value)
            )

        payload = json.dumps(
            llm_request.model_dump(exclude_none=True),
            default=serialize,
            ensure_ascii=False,
        )
        await budget.charge_model(len(payload.encode()), research=name != "rca")

    prompt = (Path(__file__).parents[1] / "prompts" / f"{name}.md").read_text(
        encoding="utf-8"
    )
    return LlmAgent(
        name=name,
        model=model,
        description=f"GCP RCA {name} responsibility",
        instruction=prompt,
        tools=tools,
        output_schema=schema,
        output_key="result",
        before_model_callback=before_model,
        generate_content_config=types.GenerateContentConfig(
            temperature=0,
            max_output_tokens=settings.model_max_output_tokens,
            http_options=types.HttpOptions(
                timeout=int(settings.model_request_timeout_seconds * 1000)
            ),
        ),
    )
