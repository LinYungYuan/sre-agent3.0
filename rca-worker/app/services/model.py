import json
from uuid import uuid4

from google.adk.models.base_llm import LlmCapabilities
from google.adk.models.lite_llm import LiteLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from app.services.evidence import canonical


class GatewayModel(LiteLlm):
    @property
    def capabilities(self):
        return LlmCapabilities(output_schema_and_tools=False)

    async def generate_content_async(self, llm_request, stream=False):
        request = llm_request.model_copy(deep=True)
        schema = request.config.response_schema if request.config else None
        tool_output = schema is not None and not request.config.tools
        if tool_output:
            schema = schema.model_json_schema() if isinstance(schema, type) else schema
            request.config.response_schema = None
            request.config.response_mime_type = None
            request.config.tools = [
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name="submit_structured_result",
                            description="Return the required structured result.",
                            parameters_json_schema=schema,
                        )
                    ]
                )
            ]
            request.config.tool_config = types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(
                    mode="ANY",
                    allowed_function_names=["submit_structured_result"],
                )
            )
        async for response in self.provider_responses(request, stream=stream):
            if tool_output and response.content:
                parts = response.content.parts or []
                calls = [part.function_call for part in parts if part.function_call]
                if calls:
                    if len(calls) != 1 or calls[0].name != "submit_structured_result":
                        raise ValueError("unexpected structured output tool")
                    response = LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[types.Part.from_text(text=canonical(calls[0].args))],
                        ),
                        usage_metadata=response.usage_metadata,
                    )
            yield response

    async def provider_responses(self, request, stream=False):
        import httpx
        from openai import AsyncOpenAI

        args = dict(self._additional_args)
        verify = args.pop("ssl_verify", True)
        async with AsyncOpenAI(
            api_key=args.get("api_key"),
            base_url=args.get("api_base"),
            max_retries=0,
            http_client=httpx.AsyncClient(
                verify=verify, timeout=args.get("timeout", 60)
            ),
        ) as client:
            runtime = self.model_copy()
            runtime._additional_args = {**args, "client": client}
            async for response in super(GatewayModel, runtime).generate_content_async(
                request, stream=stream
            ):
                yield response


def build_model(settings):
    raw = settings.model_authorization.get_secret_value()
    token = raw[7:] if raw.lower().startswith("bearer ") else raw
    return GatewayModel(
        model=settings.model_name,
        custom_llm_provider="openai",
        api_base=settings.model_api_base or "http://127.0.0.1:1/unconfigured",
        api_key=token or "unconfigured",
        timeout=settings.model_request_timeout_seconds,
        num_retries=0,
        ssl_verify=settings.model_ca_bundle or settings.model_tls_verify,
    )


class AdkAgentRunner:
    def __init__(self, agents, budget):
        self.agents, self.budget = agents, budget

    async def call(self, name: str, payload: dict):
        from google.adk.agents.run_config import RunConfig
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService

        service = InMemorySessionService()
        session = await service.create_session(
            app_name="app", user_id="rca", session_id=str(uuid4())
        )
        runner = Runner(
            agent=self.agents[name], app_name="app", session_service=service
        )
        texts = []
        message = types.Content(
            role="user", parts=[types.Part.from_text(text=canonical(payload))]
        )
        try:
            async for event in runner.run_async(
                user_id="rca",
                session_id=session.id,
                new_message=message,
                run_config=RunConfig(
                    max_llm_calls=self.budget.settings.agent_max_model_calls
                ),
            ):
                if event.is_final_response() and event.content:
                    texts = [
                        part.text for part in event.content.parts or [] if part.text
                    ]
            current = await service.get_session(
                app_name="app", user_id="rca", session_id=session.id
            )
            result = current.state.get("result") if current else None
            return result if result is not None else json.loads("".join(texts))
        finally:
            await runner.close()
