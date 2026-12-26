import json

from agent_runtime_demo.types import ModelTurn, RoutingContext, RuntimeState, ToolCall


class DeterministicSmokeProvider:
    """A no-network provider used to prove the complete runtime/tool loop."""

    def __init__(self):
        self.calls = 0

    def fork(self, *, stream: bool | None = None) -> "DeterministicSmokeProvider":
        if stream is True:
            raise ValueError("DeterministicSmokeProvider does not support streaming")
        return DeterministicSmokeProvider()

    def complete(
        self,
        state: RuntimeState,
        tools: list[dict],
        _routing_context: RoutingContext,
    ) -> ModelTurn:
        self.calls += 1
        if self.calls == 1:
            arguments = {"command": "printf 'agent-runtime-demo-smoke\\n'"}
            raw_call = {
                "id": "smoke-call-1",
                "type": "function",
                "function": {
                    "name": "shell",
                    "arguments": json.dumps(arguments),
                },
            }
            return ModelTurn(
                assistant_message={"role": "assistant", "content": "", "tool_calls": [raw_call]},
                content="",
                tool_calls=[ToolCall(id="smoke-call-1", name="shell", arguments=arguments)],
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                route_info={"selected_model": "deterministic-smoke"},
            )

        tool_messages = [message for message in state.messages if message.get("role") == "tool"]
        if not tool_messages or "agent-runtime-demo-smoke" not in tool_messages[-1].get("content", ""):
            raise RuntimeError("Smoke provider did not receive the expected tool result")
        content = "Deterministic agent runtime smoke test completed."
        return ModelTurn(
            assistant_message={"role": "assistant", "content": content},
            content=content,
            tool_calls=[],
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            route_info={"selected_model": "deterministic-smoke"},
        )
