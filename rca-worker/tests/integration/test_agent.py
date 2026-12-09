import json

import pytest
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types


@pytest.mark.asyncio
async def test_root_rejects_invalid_event_without_model_or_db(monkeypatch):
    monkeypatch.setenv("RCA_MODE", "live")
    from app.agent import app

    service = InMemorySessionService()
    session = await service.create_session(app_name="app", user_id="fixture")
    runner = Runner(app=app, session_service=service)
    try:
        events = [
            event
            async for event in runner.run_async(
                user_id="fixture",
                session_id=session.id,
                new_message=types.Content(
                    role="user", parts=[types.Part.from_text(text="{}")]
                ),
            )
        ]
        texts = [
            part.text
            for event in events
            if event.content
            for part in event.content.parts or []
            if part.text
        ]
        assert json.loads(texts[-1])["failure_code"] == "VALIDATION_FAILED"
    finally:
        await runner.close()
