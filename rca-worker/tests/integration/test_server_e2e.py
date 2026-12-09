import json
from uuid import uuid4

from fastapi.testclient import TestClient


def test_http_fixture_and_preserved_a2a_surface(monkeypatch):
    monkeypatch.setenv("RCA_MODE", "fixture")
    from app.fast_api_app import app

    with TestClient(app) as client:
        card = client.get("/a2a/app/.well-known/agent-card.json")
        assert card.status_code == 200
        session_id = str(uuid4())
        response = client.post(
            f"/apps/app/users/fixture/sessions/{session_id}", json={}
        )
        assert response.status_code == 200
        result = client.post(
            "/run_sse",
            json={
                "app_name": "app",
                "user_id": "fixture",
                "session_id": session_id,
                "new_message": {"role": "user", "parts": [{"text": "fixture:gke-oom"}]},
            },
        )
        assert result.status_code == 200
        outputs = []
        for line in result.text.splitlines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                for part in (event.get("content") or {}).get("parts", []):
                    if "text" in part:
                        outputs.append(json.loads(part["text"]))
        assert outputs[-1]["mode"] == "fixture"
        assert outputs[-1]["report"]["result_status"] == "COMPLETE"
