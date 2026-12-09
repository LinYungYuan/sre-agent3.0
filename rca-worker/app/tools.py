import json

from app.mcp.policy import ALLOWLIST


def make_tools(agent_name: str, broker):
    async def list_sources() -> dict:
        """List the MCP sources authorized for this investigator and platform."""
        sources = set(ALLOWLIST.get(agent_name, {}))
        sources = {source for source in sources if broker.gateway.endpoints.get(source)}
        if broker.context.resource.platform != "gke":
            sources.discard("gke")
        if broker.context.resource.platform != "cloud_run":
            sources.discard("cloud_run")
        return {"sources": sorted(sources)}

    async def list_source_tools(source: str) -> dict:
        """Discover callable read-only tools with operator-verified scope bindings."""
        return await broker.catalog(agent_name, source)

    async def query_mcp(
        source: str, tool_name: str, arguments_json: str = "{}"
    ) -> dict:
        """Query a scoped MCP tool; arguments_json may contain only listed pagination parameters. The broker binds project, resource and time. Cite its evidence_id."""
        try:
            if len(arguments_json) > 4096:
                raise ValueError("arguments too large")
            arguments = json.loads(arguments_json)
            if not isinstance(arguments, dict):
                raise ValueError("expected object")
        except (ValueError, TypeError):
            return {
                "status": "error",
                "failure_code": "VALIDATION_FAILED",
                "message": "arguments_json must be a bounded JSON object",
            }
        return await broker.query(agent_name, source, tool_name, arguments)

    return [list_sources, list_source_tools, query_mcp]
