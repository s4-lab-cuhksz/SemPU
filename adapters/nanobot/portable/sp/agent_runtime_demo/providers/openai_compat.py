import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from agent_runtime_demo.selfcheck_deadline import bounded_timeout

from agent_runtime_demo.types import ModelTurn, RoutingContext, RuntimeState, ToolCall
from agent_runtime_demo.context_compaction import compact_messages


class ProviderError(RuntimeError):
    """Raised when the provider request or response is invalid."""


class OpenAICompatibleProvider:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_seconds: float = 120.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_seconds = float(
            os.getenv("AGENT_RUNTIME_PROVIDER_TIMEOUT", str(timeout_seconds))
        )

    def fork(self, *, stream: bool | None = None) -> "OpenAICompatibleProvider":
        """Return a fresh stateless provider configured for the same endpoint.

        Chat Completions requests from this adapter are always non-streaming,
        so ``stream=False`` is accepted as a generic worker override.
        """
        if stream is True:
            raise ValueError("OpenAICompatibleProvider does not support streaming")
        return OpenAICompatibleProvider(
            base_url=self.base_url,
            model=self.model,
            api_key=self.api_key,
            timeout_seconds=self.timeout_seconds,
        )

    def complete(
        self,
        state: RuntimeState,
        tools: list[dict],
        routing_context: RoutingContext,
    ) -> ModelTurn:
        headers = self._headers(state)
        requested_model = routing_context.requested_model or self.model
        forbid_reasoning = os.getenv(
            "AGENT_RUNTIME_FORBID_REASONING", "true"
        ).strip().lower() in {"1", "true", "yes", "on"}
        if forbid_reasoning and routing_context.reasoning_mode != "off":
            raise ProviderError(
                "Hard no-reasoning route rejected reasoning_mode="
                f"{routing_context.reasoning_mode!r}"
            )
        tool_choice = "auto"
        if (
            len(tools) == 1
            and tools[0].get("function", {}).get("name")
            in {"choose_execution_mode", "choose_execution_mode_v2"}
        ) or (len(tools) == 1 and state.tool_repair_mode):
            tool_choice = "required"
        if os.getenv("AGENT_RUNTIME_OUTPUT_GUARD", "0") == "1":
            from agent_runtime_demo.output_guard import tool_choice as guard_tool_choice
            tool_choice = guard_tool_choice(state, tools, tool_choice)
        max_request_chars = int(os.getenv("AGENT_RUNTIME_MAX_REQUEST_CHARS", "524288"))
        compact_tool_chars = int(
            os.getenv("AGENT_RUNTIME_COMPACT_TOOL_RESULT_CHARS", "4096")
        )
        request_messages, compaction = compact_messages(
            state.messages,
            max_chars=max_request_chars,
            per_message_chars=compact_tool_chars,
        )
        payload: dict[str, Any] = {
            "model": requested_model,
            "messages": request_messages,
            "temperature": 0,
            "stream": False,
            "chat_template_kwargs": {
                "enable_thinking": os.getenv(
                    "AGENT_RUNTIME_ENABLE_THINKING", "false"
                ).strip().lower()
                in {"1", "true", "yes", "on"}
            },
        }
        if routing_context.reasoning_mode == "off":
            # DeepSeek V4 thinking is enabled by default and is controlled by
            # this top-level OpenAI-compatible extension.  The generic Qwen
            # chat-template hint above is insufficient for DeepSeek routes.
            payload["thinking"] = {"type": "disabled"}
        elif routing_context.reasoning_mode == "on":
            payload["thinking"] = {"type": "enabled"}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        max_output_tokens = os.getenv("AGENT_RUNTIME_MAX_OUTPUT_TOKENS", "").strip()
        if state.pending_v2_offer is not None or state.pending_parallel_offer is not None:
            max_output_tokens = os.getenv(
                "AGENT_RUNTIME_OFFER_MAX_OUTPUT_TOKENS", "1024"
            ).strip()
        elif state.tool_repair_mode:
            max_output_tokens = os.getenv(
                "AGENT_RUNTIME_CHUNK_REPAIR_MAX_OUTPUT_TOKENS", "4096"
            ).strip()
        if max_output_tokens:
            payload["max_tokens"] = int(max_output_tokens)
        from .review_stream import applies as review_stream_applies, read_submission
        review_stream = review_stream_applies(state, tools)
        if review_stream:
            # Internal wire streaming only: fork(stream=False) still emits no UI deltas.
            # Keep the full existing token budget for source code and failure reviews.
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
            payload["tool_choice"] = {"type": "function", "function": {"name": "submit_self_check"}}
            tool_choice = payload["tool_choice"]
            headers["Accept"] = "text/event-stream"
        if state.inference_request_id:
            payload["rid"] = state.inference_request_id
        if state.inference_session_id:
            payload["session_id"] = state.inference_session_id
        logical_kv_worker = self._logical_kv_worker(state)
        session_opened = False
        if logical_kv_worker:
            open_result = self._session_request(
                logical_kv_worker,
                "/open_session",
                {
                    "session_id": state.inference_session_id,
                    "capacity_of_str_len": int(
                        os.getenv(
                            "AGENT_RUNTIME_SGLANG_SESSION_CAPACITY_CHARS",
                            "262144",
                        )
                    ),
                },
            )
            if not open_result.get("ok"):
                raise ProviderError(
                    "SGLang logical KV session open failed: "
                    f"{open_result!r}"
                )
            session_opened = True
            payload["session_params"] = {
                "id": state.inference_session_id,
                "replace": True,
            }
            headers["X-SemServe-KV-Lifecycle"] = "per-request"
        request_base_url = (
            f"{logical_kv_worker}/v1" if logical_kv_worker else self.base_url
        )
        request = Request(
            f"{request_base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(request, timeout=bounded_timeout(self.timeout_seconds)) as response:
                stream_receipt = {}
                if review_stream:
                    data, stream_receipt = read_submission(response)
                else:
                    data = json.loads(response.read().decode("utf-8"))
                route_info = self._route_info(
                    response.headers,
                    data,
                    requested_model=requested_model,
                )
                finish_reason = str(data.get("choices", [{}])[0].get("finish_reason") or "")
                route_info["finish_reason"] = finish_reason
                route_info["output_budget_exhausted"] = finish_reason == "length"
                route_info["context_compaction"] = compaction
                route_info["requested_reasoning"] = routing_context.reasoning_mode
                route_info["output_guard_tool_choice"] = tool_choice
                route_info.update(stream_receipt)
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise ProviderError(f"Provider returned HTTP {exc.code}: {body[:2000]}") from exc
        except URLError as exc:
            raise ProviderError(f"Provider connection failed: {exc.reason}") from exc
        except (TimeoutError, json.JSONDecodeError) as exc:
            raise ProviderError(f"Provider response failed: {exc}") from exc
        finally:
            if session_opened:
                close_result = self._session_request(
                    logical_kv_worker,
                    "/close_session",
                    {"session_id": state.inference_session_id},
                )
                if "route_info" in locals():
                    route_info["logical_kv_session"] = {
                        "worker_url": logical_kv_worker,
                        "transport": "direct_worker",
                        "open": open_result,
                        "close": close_result,
                    }

        if logical_kv_worker and self._requires_session_fallback(data):
            retry_payload = dict(payload)
            retry_payload.pop("session_params", None)
            retry_headers = dict(headers)
            retry_headers.pop("X-SemServe-KV-Lifecycle", None)
            retry_request = Request(
                f"{request_base_url}/chat/completions",
                data=json.dumps(retry_payload).encode("utf-8"),
                headers=retry_headers,
                method="POST",
            )
            try:
                with urlopen(retry_request, timeout=bounded_timeout(self.timeout_seconds)) as response:
                    if review_stream:
                        data, stream_receipt = read_submission(response)
                    else:
                        data = json.loads(response.read().decode("utf-8"))
                    route_info = self._route_info(
                        response.headers,
                        data,
                        requested_model=requested_model,
                    )
                    finish_reason = str(
                        data.get("choices", [{}])[0].get("finish_reason") or ""
                    )
                    route_info["finish_reason"] = finish_reason
                    route_info["output_budget_exhausted"] = finish_reason == "length"
                    if review_stream:
                        route_info.update(stream_receipt)
            except HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                raise ProviderError(
                    f"Provider fallback returned HTTP {exc.code}: {body[:2000]}"
                ) from exc
            except URLError as exc:
                raise ProviderError(
                    f"Provider fallback connection failed: {exc.reason}"
                ) from exc
            except (TimeoutError, json.JSONDecodeError) as exc:
                raise ProviderError(f"Provider fallback response failed: {exc}") from exc
            route_info["logical_kv_session"] = {
                "worker_url": logical_kv_worker,
                "transport": "direct_worker",
                "open": open_result,
                "close": close_result,
                "fallback": {
                    "reason": "session_auto_tool_nan",
                    "retried_without_session": True,
                },
            }

        try:
            assistant_message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"Invalid chat completion response: {data!r}") from exc

        usage = data.get("usage") or {}
        completion_details = usage.get("completion_tokens_details") or {}
        reasoning_tokens = int(completion_details.get("reasoning_tokens") or 0)
        reasoning_content = str(assistant_message.get("reasoning_content") or "")
        if forbid_reasoning and (reasoning_tokens or reasoning_content):
            raise ProviderError(
                "Provider returned reasoning on a hard no-reasoning route: "
                f"reasoning_tokens={reasoning_tokens}"
            )

        return ModelTurn(
            assistant_message=assistant_message,
            content=assistant_message.get("content") or "",
            tool_calls=self._parse_tool_calls(assistant_message),
            usage=self._normalize_usage(data.get("usage", {})),
            route_info=route_info,
        )

    def _logical_kv_worker(self, state: RuntimeState) -> str:
        enabled = os.getenv(
            "AGENT_RUNTIME_SGLANG_LOGICAL_KV_RELEASE", "false"
        ).strip().lower() in {"1", "true", "yes", "on"}
        if not enabled:
            return ""
        if not state.inference_session_id:
            raise ProviderError(
                "logical KV release requires inference_session_id"
            )
        worker_url = os.getenv(
            "AGENT_RUNTIME_SGLANG_SESSION_WORKER_URL", ""
        ).rstrip("/")
        if not worker_url:
            raise ProviderError(
                "logical KV release requires "
                "AGENT_RUNTIME_SGLANG_SESSION_WORKER_URL"
            )
        return worker_url

    @staticmethod
    def _requires_session_fallback(data: dict[str, Any]) -> bool:
        try:
            choice = data["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError):
            return False
        return bool(
            choice.get("matched_stop") == "NaN happened"
            or (
                message.get("content") == "<tool_call>"
                and not message.get("tool_calls")
            )
        )

    def _session_request(
        self,
        worker_url: str,
        path: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        request = Request(
            worker_url + path,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=bounded_timeout(self.timeout_seconds)) as response:
                raw = response.read()
                result: dict[str, Any] = {
                    "ok": 200 <= response.status < 300,
                    "status": response.status,
                }
                if raw:
                    try:
                        result["body"] = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        result["body"] = raw.decode(
                            "utf-8", errors="replace"
                        )[:1000]
                return result
        except HTTPError as exc:
            return {
                "ok": False,
                "status": exc.code,
                "error": exc.read().decode(
                    "utf-8", errors="replace"
                )[:1000],
            }
        except (URLError, OSError, TimeoutError) as exc:
            return {"ok": False, "error": str(exc)}

    def _headers(self, state: RuntimeState | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if state is not None and state.inference_request_id:
            headers["X-SGLang-Rid"] = state.inference_request_id
        if state is not None and state.inference_session_id:
            headers["X-SGLang-Session-Id"] = state.inference_session_id
            headers["X-SMG-Routing-Key"] = (
                state.gateway_routing_key or state.inference_session_id
            )
        return headers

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
        }

    @staticmethod
    def _parse_tool_calls(message: dict[str, Any]) -> list[ToolCall]:
        calls = []
        for raw_call in message.get("tool_calls") or []:
            function = raw_call.get("function", {})
            raw_arguments = function.get("arguments", "{}")
            try:
                arguments = json.loads(raw_arguments)
            except (json.JSONDecodeError, TypeError):
                arguments = {"_invalid_json": raw_arguments}
            calls.append(
                ToolCall(
                    id=str(raw_call.get("id", "")),
                    name=str(function.get("name", "")),
                    arguments=arguments,
                )
            )
        return calls

    @staticmethod
    def _normalize_usage(usage: dict[str, Any]) -> dict[str, int]:
        normalized = {}
        for key, value in usage.items():
            if isinstance(value, int):
                normalized[key] = value
        # Chat Completions uses prompt/completion token names, while the
        # Responses-facing runtime and benchmark reports use input/output.
        # Preserve the wire fields and add the canonical aliases so direct
        # Runtime -> Gateway execution reports the same metrics as VSR mode.
        if "input_tokens" not in normalized and "prompt_tokens" in normalized:
            normalized["input_tokens"] = normalized["prompt_tokens"]
        if "output_tokens" not in normalized and "completion_tokens" in normalized:
            normalized["output_tokens"] = normalized["completion_tokens"]
        if "total_tokens" not in normalized:
            normalized["total_tokens"] = normalized.get("input_tokens", 0) + normalized.get(
                "output_tokens", 0
            )
        return normalized
