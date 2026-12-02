"""Explicit whitelist and argument checks for SIWC function tools."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from src.services.agent.action_policy import ActionPolicy


@dataclass(frozen=True, slots=True)
class RegisteredTool:
    definition: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[Any]]
    capability: str = "read"


class AgentToolRegistry:
    def __init__(self, policy: ActionPolicy):
        self._policy = policy
        self._tools: dict[str, RegisteredTool] = {}

    def register(self, definition: dict[str, Any], handler: Callable[[dict[str, Any]], Awaitable[Any]],
                 *, capability: str = "read") -> None:
        name = str(definition.get("name") or "")
        if not name or definition.get("type") != "function" or name in self._tools:
            raise ValueError("Invalid or duplicate agent tool registration.")
        self._tools[name] = RegisteredTool(definition, handler, capability)

    def definitions(self) -> list[dict[str, Any]]:
        return [tool.definition for tool in self._tools.values()]

    async def execute(self, name: str, arguments: dict[str, Any], *, owner_confirmed: bool = False) -> Any:
        tool = self._tools.get(name)
        if tool is None:
            raise RuntimeError("SIWC requested an unregistered agent tool.")
        self._policy.require(tool.capability, owner_confirmed=owner_confirmed)
        self._validate_arguments(tool.definition, arguments)
        result = tool.handler(arguments)
        return await result if inspect.isawaitable(result) else result

    @staticmethod
    def _validate_arguments(definition: dict[str, Any], arguments: dict[str, Any]) -> None:
        parameters = definition.get("parameters") or {}
        properties = parameters.get("properties") or {}
        required = set(parameters.get("required") or [])
        if not isinstance(arguments, dict) or set(arguments) != set(properties) or not required.issubset(arguments):
            raise RuntimeError("SIWC supplied unexpected agent tool arguments.")
        for key, schema in properties.items():
            expected = schema.get("type")
            value = arguments[key]
            if expected == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
                raise RuntimeError("SIWC supplied an invalid integer tool argument.")
            if expected == "string" and not isinstance(value, str):
                raise RuntimeError("SIWC supplied an invalid string tool argument.")
            if expected == "boolean" and not isinstance(value, bool):
                raise RuntimeError("SIWC supplied an invalid boolean tool argument.")
            if expected == "array" and not isinstance(value, list):
                raise RuntimeError("SIWC supplied an invalid array tool argument.")
            if expected == "object" and not isinstance(value, dict):
                raise RuntimeError("SIWC supplied an invalid object tool argument.")
