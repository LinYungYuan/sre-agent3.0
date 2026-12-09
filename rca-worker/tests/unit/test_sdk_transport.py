import json

import httpx2
import pytest

from app.config import Settings


@pytest.mark.asyncio
async def test_actual_sdk_session_preserves_typed_result_error(monkeypatch):
    from app.mcp.gateway import Gateway, GatewayError

    async def server(request):
        if request.method != "POST":
            return httpx2.Response(405)
        message = json.loads(await request.aread())
        if "id" not in message:
            return httpx2.Response(202)
        method = message["method"]
        if method == "initialize":
            result = {
                "protocolVersion": message["params"]["protocolVersion"],
                "serverInfo": {"name": "fixture", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "get_service",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            }
        elif method == "tools/call":
            result = {
                "content": [{"type": "text", "text": "synthetic permission denied"}],
                "isError": True,
            }
        else:
            pytest.fail(f"unexpected SDK request {method}")
        return httpx2.Response(
            200, json={"jsonrpc": "2.0", "id": message["id"], "result": result}
        )

    monkeypatch.setattr(
        "app.mcp.gateway.LimitedTransport",
        lambda verify, limit: httpx2.MockTransport(server),
    )
    gateway = Gateway(
        Settings(
            _env_file=None,
            cloud_run_mcp_url="https://fixture.invalid/mcp",
            mcp_authorization="synthetic-token",
        )
    )
    await gateway.discover("cloud_run")
    with pytest.raises(GatewayError) as error:
        await gateway.call("cloud_run", "get_service", {})
    assert error.value.code == "MCP_RESULT_INVALID"
