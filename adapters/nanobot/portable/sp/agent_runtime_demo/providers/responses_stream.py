from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

from agent_runtime_demo.providers.base import ProviderCancelled


StreamEventHandler = Callable[[dict[str, Any]], None]


class StreamResponseError(RuntimeError):
    """Raised when a Responses stream reports failure or is malformed."""


class ResponsesStreamDecoder:
    """Decode standard Responses SSE and VSR 0.3 Chat chunk compatibility SSE."""

    def __init__(
        self,
        event_handler: StreamEventHandler | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ):
        self.event_handler = event_handler
        self.is_cancelled = is_cancelled or (lambda: False)
        self.text_parts: list[str] = []
        self.tool_calls: dict[str, dict[str, Any]] = {}
        self.completed_tool_keys: set[str] = set()
        self.response_id = ""
        self.model = ""
        self.usage: dict[str, int] = {}
        self.completed_response: dict[str, Any] | None = None
        self.saw_done = False
        self.saw_chat_chunk = False

    def decode(self, lines: Iterable[bytes | str]) -> dict[str, Any]:
        for event_name, raw_data in self._iter_sse(lines):
            self._check_cancelled()
            if raw_data == "[DONE]":
                self.saw_done = True
                break
            try:
                payload = json.loads(raw_data)
            except json.JSONDecodeError as exc:
                raise StreamResponseError(f"Invalid SSE JSON: {raw_data[:1000]}") from exc
            self._consume(event_name, payload)

        self._check_cancelled()
        if self.completed_response is not None:
            return self.completed_response
        if not self.saw_done and not self.saw_chat_chunk:
            raise StreamResponseError("Responses stream ended without a terminal event")
        response = self._build_compat_response()
        self._emit(
            "completed",
            response_id=str(response.get("id") or self.response_id),
            usage=response.get("usage") or {},
        )
        return response

    def _iter_sse(
        self, lines: Iterable[bytes | str]
    ) -> Iterable[tuple[str, str]]:
        event_name = ""
        data_lines: list[str] = []
        for raw_line in lines:
            self._check_cancelled()
            line = (
                raw_line.decode("utf-8", errors="replace")
                if isinstance(raw_line, bytes)
                else raw_line
            ).rstrip("\r\n")
            if not line:
                if data_lines:
                    yield event_name, "\n".join(data_lines)
                event_name = ""
                data_lines = []
                continue
            if line.startswith(":"):
                continue
            field, separator, value = line.partition(":")
            if not separator:
                continue
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                event_name = value
            elif field == "data":
                data_lines.append(value)
        if data_lines:
            yield event_name, "\n".join(data_lines)

    def _consume(self, event_name: str, payload: dict[str, Any]) -> None:
        event_type = str(payload.get("type") or event_name)
        if payload.get("object") == "chat.completion.chunk":
            self._consume_chat_chunk(payload)
            return

        if event_type == "response.created":
            response = payload.get("response") or {}
            self.response_id = str(response.get("id") or self.response_id)
            self.model = str(response.get("model") or self.model)
            self._emit("response_created", response_id=self.response_id)
        elif event_type == "response.output_text.delta":
            delta = str(payload.get("delta") or "")
            self.text_parts.append(delta)
            self._emit("text_delta", delta=delta)
        elif event_type == "response.output_item.added":
            item = payload.get("item") or {}
            if item.get("type") == "function_call":
                self._update_standard_tool(payload, item, emit_started=True)
        elif event_type == "response.function_call_arguments.delta":
            key = self._standard_tool_key(payload, payload)
            tool = self.tool_calls.setdefault(key, self._empty_tool(key))
            delta = str(payload.get("delta") or "")
            tool["arguments"] += delta
            self._emit(
                "tool_arguments_delta",
                item_id=tool["item_id"],
                call_id=tool["call_id"],
                delta=delta,
            )
        elif event_type == "response.function_call_arguments.done":
            key = self._standard_tool_key(payload, payload)
            tool = self.tool_calls.setdefault(key, self._empty_tool(key))
            if isinstance(payload.get("arguments"), str):
                tool["arguments"] = payload["arguments"]
            self._emit_tool_completed(key)
        elif event_type == "response.output_item.done":
            item = payload.get("item") or {}
            if item.get("type") == "function_call":
                key = self._update_standard_tool(payload, item)
                self._emit_tool_completed(key)
        elif event_type == "response.completed":
            response = payload.get("response") or {}
            if not isinstance(response.get("output"), list):
                response = self._build_compat_response(response)
            self.completed_response = response
            self._emit(
                "completed",
                response_id=str(response.get("id") or self.response_id),
                usage=response.get("usage") or {},
            )
        elif event_type in {"response.failed", "response.incomplete", "error"}:
            error = payload.get("error") or (payload.get("response") or {}).get("error")
            self._emit("failed", error=error or payload)
            raise StreamResponseError(f"Responses stream failed: {error or payload}")

    def _consume_chat_chunk(self, payload: dict[str, Any]) -> None:
        self.saw_chat_chunk = True
        self.response_id = str(payload.get("id") or self.response_id)
        self.model = str(payload.get("model") or self.model)
        raw_usage = payload.get("usage") or {}
        if raw_usage:
            self.usage = {
                "input_tokens": int(raw_usage.get("prompt_tokens") or 0),
                "output_tokens": int(raw_usage.get("completion_tokens") or 0),
                "total_tokens": int(raw_usage.get("total_tokens") or 0),
            }

        for choice in payload.get("choices") or []:
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if isinstance(content, str) and content:
                self.text_parts.append(content)
                self._emit("text_delta", delta=content)
            for raw_call in delta.get("tool_calls") or []:
                index = str(raw_call.get("index", 0))
                key = f"chat:{index}"
                tool = self.tool_calls.setdefault(key, self._empty_tool(key))
                if raw_call.get("id"):
                    tool["call_id"] = str(raw_call["id"])
                    tool["item_id"] = str(raw_call["id"])
                function = raw_call.get("function") or {}
                if function.get("name"):
                    tool["name"] = str(function["name"])
                    self._emit(
                        "tool_call_started",
                        item_id=tool["item_id"],
                        call_id=tool["call_id"],
                        name=tool["name"],
                        index=int(index),
                    )
                arguments_delta = function.get("arguments")
                if isinstance(arguments_delta, str) and arguments_delta:
                    tool["arguments"] += arguments_delta
                    self._emit(
                        "tool_arguments_delta",
                        item_id=tool["item_id"],
                        call_id=tool["call_id"],
                        delta=arguments_delta,
                    )
            if choice.get("finish_reason") == "tool_calls":
                for key in list(self.tool_calls):
                    self._emit_tool_completed(key)

    def _update_standard_tool(
        self,
        payload: dict[str, Any],
        item: dict[str, Any],
        emit_started: bool = False,
    ) -> str:
        key = self._standard_tool_key(payload, item)
        tool = self.tool_calls.setdefault(key, self._empty_tool(key))
        tool["item_id"] = str(item.get("id") or tool["item_id"])
        tool["call_id"] = str(item.get("call_id") or tool["call_id"])
        tool["name"] = str(item.get("name") or tool["name"])
        if isinstance(item.get("arguments"), str) and item["arguments"]:
            tool["arguments"] = item["arguments"]
        if emit_started:
            self._emit(
                "tool_call_started",
                item_id=tool["item_id"],
                call_id=tool["call_id"],
                name=tool["name"],
                index=payload.get("output_index"),
            )
        return key

    @staticmethod
    def _standard_tool_key(payload: dict[str, Any], item: dict[str, Any]) -> str:
        return str(
            item.get("item_id")
            or item.get("id")
            or payload.get("item_id")
            or f"output:{payload.get('output_index', 0)}"
        )

    @staticmethod
    def _empty_tool(key: str) -> dict[str, Any]:
        return {"item_id": key, "call_id": "", "name": "", "arguments": ""}

    def _emit_tool_completed(self, key: str) -> None:
        if key in self.completed_tool_keys:
            return
        self.completed_tool_keys.add(key)
        tool = self.tool_calls[key]
        self._emit(
            "tool_call_completed",
            item_id=tool["item_id"],
            call_id=tool["call_id"],
            name=tool["name"],
            arguments=tool["arguments"],
        )

    def _build_compat_response(
        self, response: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        output = []
        text = "".join(self.text_parts)
        if text:
            output.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                    "status": "completed",
                }
            )
        for tool in self.tool_calls.values():
            output.append(
                {
                    "type": "function_call",
                    "id": tool["item_id"],
                    "call_id": tool["call_id"],
                    "name": tool["name"],
                    "arguments": tool["arguments"],
                    "status": "completed",
                }
            )
        base = dict(response or {})
        base.update(
            {
                "id": str(base.get("id") or self.response_id),
                "object": "response",
                "model": str(base.get("model") or self.model),
                "status": "completed",
                "output": output,
                "output_text": text,
                "usage": base.get("usage") or self.usage,
            }
        )
        return base

    def _emit(self, event_type: str, **data: Any) -> None:
        if self.event_handler is not None:
            self.event_handler({"type": event_type, **data})
        self._check_cancelled()

    def _check_cancelled(self) -> None:
        if self.is_cancelled():
            raise ProviderCancelled("Responses stream was cancelled")
