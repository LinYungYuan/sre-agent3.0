import asyncio
import time
from collections import Counter
from copy import deepcopy

from app.config import Settings


class BudgetExceeded(RuntimeError):
    def __init__(
        self, message="investigation budget exhausted", code="DEADLINE_EXCEEDED"
    ):
        super().__init__(message)
        self.code = code


def reserve_usage(usage, kind, agent, source, amount, settings):
    state = deepcopy(usage or {})
    if kind == "tool":
        agents, sources = (
            state.setdefault("agents", {}),
            state.setdefault("sources", {}),
        )
        if (
            state.get("tools", 0) >= settings.rca_max_tool_calls
            or agents.get(agent, 0) >= settings.agent_max_tool_calls
            or sources.get(source, 0) >= min(5, settings.mcp_max_calls_per_source)
        ):
            raise BudgetExceeded("durable run tool budget exhausted")
        state["tools"] = state.get("tools", 0) + 1
        agents[agent], sources[source] = (
            agents.get(agent, 0) + 1,
            sources.get(source, 0) + 1,
        )
    elif kind == "model":
        if state.get("models", 0) >= settings.agent_max_model_calls:
            raise BudgetExceeded("durable run model budget exhausted")
        if state.get("input_bytes", 0) + amount > settings.agent_max_input_tokens:
            raise BudgetExceeded(
                "durable run input budget exhausted", "ANALYSIS_INPUT_TRUNCATED"
            )
        state["models"] = state.get("models", 0) + 1
        state["input_bytes"] = state.get("input_bytes", 0) + amount
    else:
        raise ValueError("unknown budget reservation kind")
    return state


class Budget:
    def __init__(self, settings: Settings, clock=time.monotonic):
        self.settings = settings
        self.clock = clock
        self.started = clock()
        self.tool_calls = 0
        self.model_calls = 0
        self.input_tokens_upper_bound = 0
        self.by_agent = Counter()
        self.by_source = Counter()
        self.lock = asyncio.Lock()
        self.reserver = None

    def remaining(self, *, research=False) -> float:
        total = self.settings.rca_deadline_seconds
        reserve = min(
            self.settings.rca_finalization_seconds,
            self.settings.agent_finalization_seconds,
            total / 4,
        )
        limit = (
            min(total - reserve, self.settings.agent_research_seconds)
            if research
            else total
        )
        return max(0.0, self.started + limit - self.clock())

    async def charge_tool(self, agent: str, source: str):
        async with self.lock:
            if (
                not self.remaining(research=True)
                or self.tool_calls >= self.settings.rca_max_tool_calls
                or self.by_agent[agent] >= self.settings.agent_max_tool_calls
                or self.by_source[source]
                >= min(5, self.settings.mcp_max_calls_per_source)
            ):
                raise BudgetExceeded()
            if self.reserver:
                await self.reserver("tool", agent, source, 0)
            self.tool_calls += 1
            self.by_agent[agent] += 1
            self.by_source[source] += 1

    async def charge_model(self, input_bytes: int, *, research=True):
        async with self.lock:
            if (
                not self.remaining(research=research)
                or self.model_calls >= self.settings.agent_max_model_calls
            ):
                raise BudgetExceeded("model/deadline budget exhausted")
            # UTF-8 bytes are a conservative upper bound, independent of provider tokenizer.
            if (
                self.input_tokens_upper_bound + input_bytes
                > self.settings.agent_max_input_tokens
            ):
                raise BudgetExceeded(
                    "input budget exhausted", "ANALYSIS_INPUT_TRUNCATED"
                )
            self.model_calls += 1
            if self.reserver:
                await self.reserver("model", "analysis", "", input_bytes)
            self.input_tokens_upper_bound += input_bytes
