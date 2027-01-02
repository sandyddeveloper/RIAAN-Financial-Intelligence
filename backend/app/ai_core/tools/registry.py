"""Fail-closed read-only ToolRegistry with token-based mutation verb blocking (Stage B3)."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from app.ai_core.errors import ToolFirewallError, ToolForbiddenError

ToolScope = Literal["portfolio", "user", "market_data"]
_VALID_SCOPES = frozenset({"portfolio", "user", "market_data"})
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")

_FORBIDDEN_MUTATION_TOKENS = frozenset(
    {
        "order",
        "orders",
        "trade",
        "trades",
        "execute",
        "exec",
        "transfer",
        "withdraw",
        "deposit",
        "post",
        "reverse",
        "delete",
        "remove",
        "mutate",
        "update",
        "create",
        "write",
        "insert",
        "drop",
        "buy",
        "sell",
        "place",
        "cancel",
        "submit",
    }
)


@dataclass(frozen=True)
class ToolExecutionContext:
    """Server-injected ownership context (never overridable by LLM tool arguments)."""

    user_id: UUID
    portfolio_id: UUID | None
    research_run_id: UUID


ToolHandler = Callable[[ToolExecutionContext, BaseModel], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    read_only: bool
    required_scope: ToolScope
    args_schema: type[BaseModel]
    handler: ToolHandler
    source_type: str


class ToolRegistry:
    """Fail-closed registry allowing ONLY explicitly read-only financial tools."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        if not _TOOL_NAME_RE.fullmatch(tool.name):
            raise ToolFirewallError(f"Invalid tool name {tool.name!r}.")
        if tool.read_only is not True:
            raise ToolForbiddenError(
                f"Tool {tool.name!r} rejected: read_only must be explicitly True."
            )
        tokens = {t for t in re.split(r"[^a-z0-9]+", tool.name.lower()) if t}
        if tokens & _FORBIDDEN_MUTATION_TOKENS:
            raise ToolForbiddenError(
                f"Tool {tool.name!r} rejected: forbidden mutation verb token detected."
            )
        if tool.required_scope not in _VALID_SCOPES:
            raise ToolFirewallError(f"Invalid required_scope {tool.required_scope!r}.")
        if not isinstance(tool.args_schema, type) or not issubclass(tool.args_schema, BaseModel):
            raise ToolFirewallError(f"Tool {tool.name!r} must declare a Pydantic BaseModel schema.")
        if tool.args_schema.model_config.get("extra") != "forbid":
            raise ToolFirewallError(
                f"Tool {tool.name!r} schema must set extra='forbid'."
            )
        if not callable(tool.handler):
            raise ToolFirewallError(f"Tool {tool.name!r} must provide a callable handler.")
        if tool.name in self._tools:
            raise ToolFirewallError(f"Duplicate tool registration: {tool.name!r}.")
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def list_names(self) -> list[str]:
        return sorted(self._tools.keys())
