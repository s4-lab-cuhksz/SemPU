import json
import os
import threading
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from agent_runtime_demo.providers.openai_compat import ProviderError
from agent_runtime_demo.providers.base import ProviderCancelled
from agent_runtime_demo.providers.responses_stream import (
    ResponsesStreamDecoder,
    StreamEventHandler,
    StreamResponseError,
)
from agent_runtime_demo.types import ModelTurn, RoutingContext, RuntimeState, ToolCall


class OpenAIResponsesProvider:
    """OpenAI Responses API adapter using explicit, stateless Item replay."""

    _VSR_REASONING_MARKER = "[agent-runtime-control: reasoning-on]"

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_seconds: float = 120.0,
        compatibility: str = "openai",
        stream: bool = False,
        stream_event_handler: StreamEventHandler | None = None,
    ):
        if compatibility not in {"openai", "vsr-0.3"}:
            raise ValueError(f"Unsupported Responses compatibility mode: {compatibility}")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_seconds = float(
            os.getenv("AGENT_RUNTIME_PROVIDER_TIMEOUT", str(timeout_seconds))
        )
        self.compatibility = compatibility
        self.stream = stream
        self.stream_event_handler = stream_event_handler
        self.previous_response_id = ""
        self.consumed_tool_call_ids: set[str] = set()
        self._cancel_event = threading.Event()
        self._response_lock = threading.Lock()
        self._active_response: Any = None
        self._last_requested_model = ""

    def fork(self, *, stream: bool | None = None) -> "OpenAIResponsesProvider":
        """Create a new, isolated Responses session.

        Endpoint configuration is copied, while response chaining,
        tool-output consumption, cancellation, and active HTTP response state
        deliberately start empty. Passing ``stream=False`` also detaches the
        stream callback, which keeps background worker output out of the
        coordinator's user-facing stream.
        """
        child_stream = self.stream if stream is None else stream
        return OpenAIResponsesProvider(
            base_url=self.base_url,
            model=self.model,
            api_key=self.api_key,
            timeout_seconds=self.timeout_seconds,
            compatibility=self.compatibility,
            stream=child_stream,
            stream_event_handler=(
                self.stream_event_handler if child_stream else None
            ),
        )

    def complete(
        self,
        state: RuntimeState,
        tools: list[dict],
        routing_context: RoutingContext,
    ) -> ModelTurn:
        requested_model = routing_context.requested_model or self.model
        forbid_reasoning = os.getenv(
            "AGENT_RUNTIME_FORBID_REASONING", "true"
        ).strip().lower() in {"1", "true", "yes", "on"}
        if forbid_reasoning and routing_context.reasoning_mode != "off":
            raise ProviderError(
                "Hard no-reasoning route rejected reasoning_mode="
                f"{routing_context.reasoning_mode!r}"
            )
        if (
            self.compatibility == "vsr-0.3"
            and self._last_requested_model
            and requested_model != self._last_requested_model
        ):
            # Response chains are backend-model specific. Escalation starts a
            # fresh chain and reconstructs the task from Runtime messages.
            self.previous_response_id = ""
            self.consumed_tool_call_ids.clear()
        input_value, consumed_call_ids = self._request_input(state.messages)
        if (
            self.compatibility == "vsr-0.3"
            and routing_context.reasoning_mode == "on"
        ):
            # VSR v0.3 owns Qwen3's chat_template_kwargs mutation.  It does not
            # honor arbitrary client-supplied chat_template_kwargs on the
            # Responses compatibility path, so expose an explicit routing
            # signal in the standard request text instead of globally changing
            # every worker's chat template.
            input_value = f"{self._VSR_REASONING_MARKER}\n{input_value}"
        tool_choice: str = "auto"
        if (
            len(tools) == 1
            and tools[0].get("function", {}).get("name")
            == "choose_execution_mode"
        ):
            # A pending Runtime offer is a protocol decision, not an optional
            # tool suggestion.  With only this tool exposed, require a tool
            # call so the model cannot spend the offer TTL on free text or
            # invisible reasoning turns.
            tool_choice = "required"
        request_tools = self._request_tools(tools)
        payload: dict[str, Any] = {
            "model": requested_model,
            "instructions": self._instructions(state.messages),
            "input": input_value,
            "temperature": 0,
            "stream": self.stream,
        }
        # Some OpenAI-compatible gateways reject ``tool_choice`` when the
        # request has no tools.  Omitting both fields is also the canonical
        # Responses API representation of a plain generation request.
        if request_tools:
            payload["tools"] = request_tools
            payload["tool_choice"] = tool_choice
        max_output_tokens = os.getenv("AGENT_RUNTIME_MAX_OUTPUT_TOKENS", "").strip()
        if not max_output_tokens and routing_context.reasoning_mode == "on":
            max_output_tokens = os.getenv(
                "AGENT_RUNTIME_REASONING_MAX_OUTPUT_TOKENS", "4096"
            ).strip()
        if max_output_tokens:
            payload["max_output_tokens"] = int(max_output_tokens)
        if state.inference_request_id:
            payload["rid"] = state.inference_request_id
        if state.inference_session_id:
            payload["session_id"] = state.inference_session_id
        if self.compatibility == "vsr-0.3" and self.previous_response_id:
            payload["previous_response_id"] = self.previous_response_id
        request = Request(
            f"{self.base_url}/responses",
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers(stream=self.stream, state=state),
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                with self._response_lock:
                    self._active_response = response
                if self.stream:
                    decoder = ResponsesStreamDecoder(
                        event_handler=self.stream_event_handler,
                        is_cancelled=self._cancel_event.is_set,
                    )
                    data = decoder.decode(response)
                else:
                    data = json.loads(response.read().decode("utf-8"))
                route_info = self._route_info(
                    response.headers, data, requested_model=requested_model
                )
        except ProviderCancelled:
            raise
        except KeyboardInterrupt as exc:
            self.cancel()
            raise ProviderCancelled("Responses stream cancelled by user") from exc
        except StreamResponseError as exc:
            raise ProviderError(str(exc)) from exc
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise ProviderError(
                f"Provider returned HTTP {exc.code}: {body[:20000]}"
            ) from exc
        except URLError as exc:
            raise ProviderError(f"Provider connection failed: {exc.reason}") from exc
        except (TimeoutError, json.JSONDecodeError) as exc:
            raise ProviderError(f"Provider response failed: {exc}") from exc
        except (OSError, ValueError, HTTPException) as exc:
            if self._cancel_event.is_set():
                raise ProviderCancelled("Responses stream was cancelled") from exc
            raise ProviderError(f"Provider stream failed: {exc}") from exc
        finally:
            with self._response_lock:
                self._active_response = None

        if not isinstance(data.get("output"), list):
            raise ProviderError(f"Invalid Responses API response: {data!r}")

        if self.compatibility == "vsr-0.3":
            response_id = str(data.get("id") or "")
            self.previous_response_id = (
                response_id if response_id.startswith("resp_") else ""
            )
            self.consumed_tool_call_ids.update(consumed_call_ids)
        self._last_requested_model = requested_model

        usage = data.get("usage") or {}
        output_details = usage.get("output_tokens_details") or {}
        reasoning_tokens = int(output_details.get("reasoning_tokens") or 0)
        if forbid_reasoning and reasoning_tokens:
            raise ProviderError(
                "Provider returned reasoning on a hard no-reasoning route: "
                f"reasoning_tokens={reasoning_tokens}"
            )

        content = self._output_text(data)
        tool_calls, raw_tool_calls = self._parse_tool_calls(data["output"])
        output_budget = int(payload.get("max_output_tokens") or 0)
        output_tokens = int((data.get("usage") or {}).get("output_tokens") or 0)
        route_info["requested_reasoning"] = routing_context.reasoning_mode
        route_info["output_budget"] = output_budget
        route_info["output_budget_exhausted"] = bool(
            output_budget
            and output_tokens >= output_budget
            and not content.strip()
            and not tool_calls
        )
        assistant_message: dict[str, Any] = {
            "role": "assistant",
            "content": content,
        }
        if raw_tool_calls:
            assistant_message["tool_calls"] = raw_tool_calls

        return ModelTurn(
            assistant_message=assistant_message,
            content=content,
            tool_calls=tool_calls,
            usage=self._normalize_usage(data.get("usage", {})),
            route_info=route_info,
        )

    def cancel(self) -> None:
        self._cancel_event.set()
        if self.stream_event_handler is not None:
            self.stream_event_handler({"type": "cancelled"})
        with self._response_lock:
            response = self._active_response
        if response is not None:
            response.close()

    def _headers(
        self, stream: bool = False, state: RuntimeState | None = None
    ) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if stream:
            headers["Accept"] = "text/event-stream"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if state is not None and state.inference_request_id:
            headers["X-SGLang-Rid"] = state.inference_request_id
        if state is not None and state.inference_session_id:
            headers["X-SGLang-Session-Id"] = state.inference_session_id
            # Runtime chooses plan affinity for all-terminal barriers and
            # attempt affinity for independently reclaimable branches.
            headers["X-SMG-Routing-Key"] = (
                state.gateway_routing_key or state.inference_session_id
            )
        return headers

    def _request_input(
        self, messages: list[dict[str, Any]]
    ) -> tuple[str | list[dict[str, Any]], set[str]]:
        if self.compatibility == "openai":
            return self._input_items(messages), set()
        return self._vsr_compat_input(messages)

    def _request_tools(self, tools: list[dict]) -> list[dict[str, Any]]:
        if self.compatibility == "openai":
            return self._tools(tools)
        return self._vsr_compat_tools(tools)

    def _vsr_compat_input(
        self, messages: list[dict[str, Any]]
    ) -> tuple[str, set[str]]:
        pending_outputs = []
        consumed_call_ids = set()
        for message in messages:
            if message.get("role") != "tool":
                continue
            call_id = str(message.get("tool_call_id") or "")
            if call_id in self.consumed_tool_call_ids:
                continue
            consumed_call_ids.add(call_id)
            pending_outputs.append(
                "Tool result for call_id "
                f"{call_id} ({message.get('name', '')}): "
                f"{message.get('content') or ''}"
            )
        if pending_outputs:
            task = self._original_user_task(messages)
            if self.previous_response_id:
                return (
                    f"Original task:\n{task}\n\nNew tool results:\n"
                    + "\n".join(pending_outputs)
                    + "\nContinue the task without repeating completed calls.",
                    consumed_call_ids,
                )
            all_outputs = []
            for message in messages:
                if message.get("role") == "tool":
                    all_outputs.append(
                        "Tool result for call_id "
                        f"{message.get('tool_call_id', '')} ({message.get('name', '')}): "
                        f"{message.get('content') or ''}"
                    )
            return (
                f"Original task:\n{task}\n\nCompleted tool results:\n"
                + "\n".join(all_outputs)
                + "\nContinue the task without repeating completed calls.",
                consumed_call_ids,
            )

        user_inputs = [
            str(message.get("content") or "")
            for message in messages
            if message.get("role") == "user" and message.get("content")
        ]
        if user_inputs:
            if len(user_inputs) > 1:
                return (
                    f"Original task:\n{user_inputs[0]}\n\nNew runtime feedback:\n"
                    f"{user_inputs[-1]}\nContinue the original task.",
                    consumed_call_ids,
                )
            return user_inputs[-1], consumed_call_ids
        return "Continue the task.", consumed_call_ids

    @staticmethod
    def _original_user_task(messages: list[dict[str, Any]]) -> str:
        return next(
            (
                str(message.get("content") or "")
                for message in messages
                if message.get("role") == "user" and message.get("content")
            ),
            "",
        )

    @staticmethod
    def _instructions(messages: list[dict[str, Any]]) -> str:
        return "\n\n".join(
            str(message.get("content") or "")
            for message in messages
            if message.get("role") == "system"
        )

    @classmethod
    def _input_items(cls, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if role == "system":
                continue
            if role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": str(message.get("tool_call_id", "")),
                        "output": str(message.get("content") or ""),
                    }
                )
                continue
            if role not in {"user", "assistant"}:
                continue

            content = message.get("content") or ""
            if content:
                items.append({"role": role, "content": str(content)})
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                raw_arguments = function.get("arguments", "{}")
                if not isinstance(raw_arguments, str):
                    raw_arguments = json.dumps(raw_arguments)
                items.append(
                    {
                        "type": "function_call",
                        "call_id": str(call.get("id") or call.get("call_id") or ""),
                        "name": str(function.get("name") or call.get("name") or ""),
                        "arguments": raw_arguments,
                    }
                )
        return items

    @staticmethod
    def _tools(tools: list[dict]) -> list[dict[str, Any]]:
        converted = []
        for tool in tools:
            function = tool.get("function") or {}
            converted.append(
                {
                    "type": "function",
                    "name": function.get("name", ""),
                    "description": function.get("description", ""),
                    "parameters": function.get(
                        "parameters", {"type": "object", "properties": {}}
                    ),
                }
            )
        return converted

    @staticmethod
    def _vsr_compat_tools(tools: list[dict]) -> list[dict[str, Any]]:
        converted = []
        for tool in tools:
            function = tool.get("function") or {}
            converted.append({"type": "function", "function": function})
        return converted

    @staticmethod
    def _output_text(data: dict[str, Any]) -> str:
        if isinstance(data.get("output_text"), str):
            return data["output_text"]
        parts = []
        for item in data.get("output") or []:
            if item.get("type") != "message":
                continue
            for content in item.get("content") or []:
                if content.get("type") in {"output_text", "text"}:
                    parts.append(str(content.get("text") or ""))
        return "".join(parts)

    @staticmethod
    def _parse_tool_calls(
        output: list[dict[str, Any]],
    ) -> tuple[list[ToolCall], list[dict[str, Any]]]:
        calls = []
        raw_calls = []
        for item in output:
            if item.get("type") != "function_call":
                continue
            call_id = str(item.get("call_id") or item.get("id") or "")
            name = str(item.get("name") or "")
            raw_arguments = item.get("arguments", "{}")
            if not isinstance(raw_arguments, str):
                raw_arguments = json.dumps(raw_arguments)
            try:
                arguments = json.loads(raw_arguments)
            except (json.JSONDecodeError, TypeError):
                arguments = {"_invalid_json": raw_arguments}
            calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
            raw_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": raw_arguments},
                }
            )
        return calls, raw_calls

    @staticmethod
    def _normalize_usage(usage: dict[str, Any]) -> dict[str, int]:
        return {key: value for key, value in usage.items() if isinstance(value, int)}

    def _route_info(
        self,
        headers: Any,
        data: dict[str, Any],
        *,
        requested_model: str | None = None,
    ) -> dict[str, Any]:
        return {
            "requested_model": requested_model or self.model,
            "selected_model": headers.get("X-VSR-Selected-Model", "")
            or headers.get("X-Selected-Model", "")
            or data.get("model", ""),
            "route_id": headers.get("X-VSR-Selected-Decision", "")
            or headers.get("X-Route-ID", ""),
            "route_confidence": headers.get("X-VSR-Selected-Confidence", ""),
            "selected_category": headers.get("X-VSR-Selected-Category", ""),
            "matched_embeddings": headers.get("X-VSR-Matched-Embeddings", ""),
            "matched_domains": headers.get("X-VSR-Matched-Domains", ""),
            "matched_complexity": headers.get("X-VSR-Matched-Complexity", ""),
            "selected_reasoning": headers.get("X-VSR-Selected-Reasoning", ""),
            "session_phase": headers.get("X-VSR-Session-Phase", ""),
            "selected_worker": headers.get("X-SGLang-Selected-Worker", ""),
            "inbound_protocol": headers.get("X-VSR-Inbound-Protocol", ""),
            "outbound_protocol": headers.get("X-VSR-Outbound-Protocol", ""),
            "response_id": data.get("id", ""),
        }
