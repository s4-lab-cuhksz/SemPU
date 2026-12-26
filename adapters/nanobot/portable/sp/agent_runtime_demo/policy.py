from dataclasses import dataclass

from agent_runtime_demo.types import ToolCall


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    allowed_tools: frozenset[str]

    def validate(self, call: ToolCall) -> str | None:
        if not call.id:
            return "tool call is missing an id"
        if call.name not in self.allowed_tools:
            return f"tool is not allowed: {call.name}"
        if "_invalid_json" in call.arguments:
            return "tool arguments are not valid JSON"
        return None

