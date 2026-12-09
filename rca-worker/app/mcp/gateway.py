import asyncio
import json
import ssl
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx2

from app.config import Settings
from app.mcp.policy import BindingProfile, PolicyError, authorize, bind
from app.services.budget import Budget, BudgetExceeded
from app.services.evidence import EvidenceRegistry, canonical


class GatewayError(RuntimeError):
    def __init__(self, message, code="MCP_TRANSPORT"):
        super().__init__(message)
        self.code = code


def grouped_cause(error):
    if isinstance(error, (GatewayError, TimeoutError, asyncio.CancelledError)):
        return error
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            if cause := grouped_cause(child):
                return cause
    return None


class LimitedStream(httpx2.AsyncByteStream):
    def __init__(self, inner, limit):
        self.inner, self.limit = inner, limit

    async def __aiter__(self):
        size = 0
        async for chunk in self.inner:
            size += len(chunk)
            if size > self.limit:
                raise GatewayError(
                    "MCP response exceeds size limit", "MCP_PAYLOAD_TOO_LARGE"
                )
            yield chunk

    async def aclose(self):
        await self.inner.aclose()


class LimitedTransport(httpx2.AsyncBaseTransport):
    def __init__(self, verify, limit):
        self.inner = httpx2.AsyncHTTPTransport(verify=verify)
        self.limit = limit

    async def handle_async_request(self, request):
        request.headers["accept-encoding"] = "identity"
        response = await self.inner.handle_async_request(request)
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            await response.aclose()
            raise GatewayError(
                "compressed MCP responses require a supported bounded decoder",
                "MCP_RESULT_INVALID",
            )
        response.stream = LimitedStream(response.stream, self.limit)
        return response

    async def aclose(self):
        await self.inner.aclose()


class Gateway:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.endpoints = settings.sources
        self.schemas = {}
        self.locks = {}

    @asynccontextmanager
    async def session(self, source: str):
        try:
            async with self._session(source) as session:
                yield session
        except BaseExceptionGroup as exc:
            if cause := grouped_cause(exc):
                raise cause from None
            raise GatewayError("MCP session failed", "MCP_TRANSPORT") from None

    @asynccontextmanager
    async def _session(self, source: str):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        url = self.endpoints.get(source, "")
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username
            or parsed.query
            or parsed.fragment
        ):
            raise GatewayError(
                "MCP endpoint is missing or invalid", "NO_SAFE_MCP_CAPABILITY"
            )
        token = self.settings.mcp_authorization.get_secret_value()
        if not token:
            raise GatewayError("MCP authorization is missing", "POLICY_DENIED")
        headers = (
            {
                "Authorization": token
                if token.lower().startswith("bearer ")
                else f"Bearer {token}"
            }
            if token
            else {}
        )
        verify = (
            ssl.create_default_context(cafile=self.settings.mcp_ca_bundle)
            if self.settings.mcp_ca_bundle
            else self.settings.mcp_tls_verify
        )
        async with httpx2.AsyncClient(
            transport=LimitedTransport(verify, self.settings.mcp_max_response_bytes),
            headers=headers,
            verify=verify,
            timeout=self.settings.mcp_timeout_seconds,
            follow_redirects=False,
        ) as client:
            async with streamable_http_client(
                url,
                http_client=client,
                max_sse_event_size=self.settings.mcp_max_response_bytes,
            ) as streams:
                async with ClientSession(
                    *streams, read_timeout_seconds=self.settings.mcp_timeout_seconds
                ) as session:
                    await session.initialize()
                    yield session

    async def discover(self, source: str) -> dict:
        lock = self.locks.setdefault(source, asyncio.Lock())
        async with lock:
            if source not in self.schemas:
                async with self.session(source) as session:
                    result = await session.list_tools()
                    # A partial catalog is rejected rather than assuming omitted tools do not exist.
                    if result.next_cursor:
                        raise GatewayError(
                            "paginated MCP catalog requires a supported profile",
                            "NO_SAFE_MCP_CAPABILITY",
                        )
                    self.schemas[source] = {
                        tool.name: tool.input_schema for tool in result.tools
                    }
            return self.schemas[source]

    async def call(self, source: str, tool: str, arguments: dict) -> dict | list:
        async with self.session(source) as session:
            current = await session.list_tools()
            schema = next(
                (item.input_schema for item in current.tools if item.name == tool), None
            )
            expected = self.schemas.get(source, {}).get(tool)
            if (
                current.next_cursor
                or expected is None
                or canonical(schema) != canonical(expected)
            ):
                raise GatewayError(
                    "tool schema changed since scope binding; refusing call",
                    "NO_SAFE_MCP_CAPABILITY",
                )
            result = await session.call_tool(tool, arguments)
            if result.is_error:
                raise GatewayError("MCP tool returned an error", "MCP_RESULT_INVALID")
            encoded = result.model_dump_json().encode()
            if len(encoded) > self.settings.mcp_max_response_bytes:
                raise GatewayError(
                    "MCP response exceeds size limit", "MCP_PAYLOAD_TOO_LARGE"
                )
            data = result.structured_content
            if isinstance(data, (dict, list)):
                return data
            parts = [
                part.text
                for part in result.content
                if getattr(part, "type", "") == "text"
            ]
            if not parts:
                return {"content": []}
            if len(parts) == 1:
                try:
                    parsed = json.loads(parts[0])
                    if isinstance(parsed, (dict, list)):
                        return parsed
                except json.JSONDecodeError:
                    pass
            return {"content": parts}


class EvidenceBroker:
    def __init__(
        self,
        context,
        gateway,
        registry: EvidenceRegistry,
        budget: Budget,
        settings: Settings,
        bindings: dict[str, BindingProfile],
    ):
        self.context, self.gateway, self.registry = context, gateway, registry
        self.budget, self.settings, self.bindings = budget, settings, bindings
        self.cache = {}
        self.inflight = {}
        self.lock = asyncio.Lock()
        self.failures = []
        self.gaps = []

    async def catalog(self, agent: str, source: str) -> dict:
        from app.mcp.policy import ALLOWLIST

        if source not in ALLOWLIST.get(agent, {}):
            return self.failure("POLICY_DENIED", "source is not allowed")
        try:
            async with asyncio.timeout(
                min(
                    self.settings.mcp_timeout_seconds,
                    self.budget.remaining(research=True),
                )
            ):
                schemas = await self.gateway.discover(source)
            return {
                "status": "success",
                "tools": [
                    {
                        "name": tool,
                        "model_parameters": self.bindings[
                            f"{source}.{tool}"
                        ].model_parameters,
                    }
                    for tool in sorted(schemas)
                    if tool in ALLOWLIST[agent][source]
                    and f"{source}.{tool}" in self.bindings
                ],
                "note": "Only operator-verified scope profiles are callable; empty catalog means missing safe capability.",
            }
        except TimeoutError:
            return self.failure("MCP_TIMEOUT", "tool discovery timed out")
        except GatewayError as exc:
            return self.failure(exc.code, str(exc))
        except Exception:
            return self.failure("MCP_TRANSPORT", "tool discovery unavailable")

    def failure(self, code, message):
        result = {"status": "error", "failure_code": code, "message": message}
        self.failures.append(result)
        return result

    async def query(self, agent: str, source: str, tool: str, arguments: dict) -> dict:
        try:
            authorize(self.context, agent, source, tool)
            profile = self.bindings.get(f"{source}.{tool}")
            if not profile:
                raise PolicyError(
                    "no operator-verified binding profile", "NO_SAFE_MCP_CAPABILITY"
                )
            async with asyncio.timeout(
                min(
                    self.settings.mcp_timeout_seconds,
                    self.budget.remaining(research=True),
                )
            ):
                schemas = await self.gateway.discover(source)
            if tool not in schemas:
                raise PolicyError(
                    "tool absent from live catalog", "NO_SAFE_MCP_CAPABILITY"
                )
            scoped = bind(
                self.context, source, profile, arguments, schemas[tool], tool=tool
            )
            key = canonical(
                [
                    str(self.context.rca_run_id),
                    source,
                    tool,
                    scoped,
                    self.context.scope.model_dump(mode="json"),
                ]
            )
            async with self.lock:
                if key in self.cache:
                    return self.cache[key]
                task = self.inflight.get(key)
                if task is None:
                    task = asyncio.create_task(
                        self.execute(agent, source, tool, scoped)
                    )
                    self.inflight[key] = task
            try:
                result = await task
            finally:
                async with self.lock:
                    self.inflight.pop(key, None)
            if result["status"] in {"success", "empty"}:
                self.cache[key] = result
            return result
        except (PolicyError, BudgetExceeded, GatewayError) as exc:
            return self.failure(exc.code, str(exc))
        except TimeoutError:
            return self.failure("MCP_TIMEOUT", "MCP operation timed out")
        except asyncio.CancelledError:
            raise
        except Exception:
            return self.failure("MCP_TRANSPORT", "MCP operation failed")

    async def execute(self, agent, source, tool, arguments):
        await self.budget.charge_tool(agent, source)
        async with asyncio.timeout(
            min(self.settings.mcp_timeout_seconds, self.budget.remaining(research=True))
        ):
            result = await self.gateway.call(source, tool, arguments)
        if not isinstance(result, (dict, list)):
            raise GatewayError(
                "MCP data must be an object or array", "MCP_RESULT_INVALID"
            )
        try:
            encoded = canonical(result).encode()
        except (TypeError, ValueError) as exc:
            raise GatewayError(
                "MCP data is not valid JSON", "MCP_RESULT_INVALID"
            ) from exc
        if len(encoded) > self.settings.mcp_max_response_bytes:
            raise GatewayError(
                "MCP response exceeds size limit", "MCP_PAYLOAD_TOO_LARGE"
            )
        collections = {
            "entries",
            "items",
            "results",
            "data",
            "traces",
            "timeSeries",
            "time_series",
            "points",
            "series",
            "content",
        }
        empty = not result or (
            isinstance(result, dict)
            and any(
                key in collections and value in ([], {})
                for key, value in result.items()
            )
        )
        if empty:
            message = f"{source}.{tool} 查無資料；不能推論系統正常或根因已確定"
            self.gaps.append(message)
            return {"status": "empty", "message": message, "data": result}
        evidence = self.registry.add(
            agent, self.gateway.endpoints[source], tool, arguments, result
        )
        return {
            "status": "success",
            "evidence_id": str(evidence.id),
            "observed_at": evidence.observed_at.isoformat(),
            "data": evidence.structured_data,
        }
