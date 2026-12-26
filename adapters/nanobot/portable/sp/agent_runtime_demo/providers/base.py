from typing import Protocol

from agent_runtime_demo.types import ModelTurn, RoutingContext, RuntimeState


class ProviderCancelled(RuntimeError):
    """Raised when an in-flight provider request is cancelled."""


class ModelProvider(Protocol):
    def fork(self, *, stream: bool | None = None) -> "ModelProvider":
        """Create an independent provider session with the same configuration.

        ``stream`` is an optional per-session override. Runtimes use
        ``stream=False`` for background workers so only the coordinator emits
        user-facing stream events.
        """
        ...

    def complete(
        self,
        state: RuntimeState,
        tools: list[dict],
        routing_context: RoutingContext,
    ) -> ModelTurn: ...
