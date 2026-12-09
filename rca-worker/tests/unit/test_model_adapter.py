import json

import pytest
from google.adk.models.lite_llm import LiteLLMClient
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from app.config import Settings
from app.schemas.models import InvestigationPlan


@pytest.mark.asyncio
async def test_openai_compatible_wire_model_and_tool_output(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    from litellm import ModelResponse

    from app.services.model import build_model

    calls = []

    class Client(LiteLLMClient):
        async def acompletion(self, model, messages, tools, **kwargs):
            calls.append({"model": model, "tools": tools, **kwargs})
            return ModelResponse(
                choices=[
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "test-call",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_structured_result",
                                        "arguments": json.dumps(
                                            {
                                                "tasks": [],
                                                "stop_reason": "enough evidence",
                                            }
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ]
            )

    model = build_model(
        Settings(
            _env_file=None,
            model_api_base="https://fixture.invalid/llm",
            model_authorization="synthetic-token",
            model_tls_verify=False,
        )
    )
    model.llm_client = Client()
    request = LlmRequest(
        contents=[
            types.Content(
                role="user", parts=[types.Part.from_text(text="Plan scoped research")]
            )
        ],
        config=types.GenerateContentConfig(response_schema=InvestigationPlan),
    )
    responses = [result async for result in model.generate_content_async(request)]
    result = json.loads(responses[-1].content.parts[0].text)
    assert result["tasks"] == []
    assert calls[0]["model"] == "dataeco:us.anthropic.claude-sonnet-5"
    assert calls[0]["custom_llm_provider"] == "openai"
    assert calls[0]["tools"][0]["function"]["name"] == "submit_structured_result"
    assert request.config.response_schema is InvestigationPlan
    import ssl

    assert (
        calls[0]["client"]._client._transport._pool._ssl_context.verify_mode
        == ssl.CERT_NONE
    )
    assert calls[0]["client"].is_closed
