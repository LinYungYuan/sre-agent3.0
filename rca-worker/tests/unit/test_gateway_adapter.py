from contextlib import asynccontextmanager

import httpx2
import pytest
from mcp import types

from app.config import Settings


@pytest.mark.asyncio
async def test_gateway_reads_installed_mcp_sdk_schema_and_structured_result():
    from app.mcp.gateway import Gateway

    class Session:
        async def list_tools(self):
            return types.ListToolsResult(
                tools=[
                    types.Tool(
                        name="get_service",
                        input_schema={"type": "object", "properties": {}},
                    )
                ]
            )

        async def call_tool(self, tool, arguments):
            return types.CallToolResult(content=[], structured_content={"ready": True})

    @asynccontextmanager
    async def session(source):
        yield Session()

    gateway = Gateway(Settings(_env_file=None))
    gateway.session = session
    assert (await gateway.discover("cloud_run"))["get_service"]["type"] == "object"
    assert await gateway.call("cloud_run", "get_service", {}) == {"ready": True}


@pytest.mark.asyncio
async def test_gateway_never_treats_mcp_error_as_evidence():
    from app.mcp.gateway import Gateway, GatewayError

    class Session:
        async def list_tools(self):
            return types.ListToolsResult(
                tools=[
                    types.Tool(
                        name="diagnose_k8s_workload",
                        input_schema={"type": "object", "properties": {}},
                    )
                ]
            )

        async def call_tool(self, tool, arguments):
            return types.CallToolResult(
                content=[types.TextContent(text="permission denied")], is_error=True
            )

    @asynccontextmanager
    async def session(source):
        yield Session()

    gateway = Gateway(Settings(_env_file=None))
    gateway.session = session
    await gateway.discover("gke")
    with pytest.raises(GatewayError, match="error"):
        await gateway.call("gke", "diagnose_k8s_workload", {})


@pytest.mark.asyncio
async def test_transport_stops_reading_oversized_json_before_parsing():
    from app.mcp.gateway import GatewayError, LimitedStream

    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b"a" * 8
            yield b"b" * 8
            pytest.fail("must stop reading at the limit")

    stream = LimitedStream(Stream(), 10)
    with pytest.raises(GatewayError, match="size"):
        async for _ in stream:
            pass
