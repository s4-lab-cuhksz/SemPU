"""Versioned host-side Critic wire contract for M5-R1."""
import importlib.util
import json
from pathlib import Path


_gateway = Path(__file__).resolve().parents[1] / "m5-plugin" / "gateway.py"
_spec = importlib.util.spec_from_file_location("m5_frozen_critic_gateway", _gateway)
original = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(original)

CONTRACT_VERSION = "m5r1-critic/1"
# ECMA-262 WhiteSpace and LineTerminator, used by the frozen JS client's trim().
_JS_TRIM = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)


class ContractError(ValueError):
    """Only a fixed classification may go in a diagnostic or client error."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _chat_text(obj):
    choices = obj.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ContractError("invalid-choices")
    choice = choices[0]
    finish = choice.get("finish_reason")
    if finish == "length":
        raise ContractError("finish-length")
    if finish in ("tool_calls", "function_call"):
        raise ContractError("tool-call")
    if finish == "content_filter":
        raise ContractError("content-filter")
    if finish != "stop":
        raise ContractError("incomplete-response")
    msg = choice.get("message")
    if not isinstance(msg, dict):
        raise ContractError("invalid-message")
    if (msg.get("role") in ("tool", "function") or msg.get("tool_calls") not in (None, [])
            or msg.get("function_call") is not None):
        raise ContractError("tool-call")
    if msg.get("role", "assistant") != "assistant":
        raise ContractError("invalid-message")
    if msg.get("refusal") not in (None, ""):
        raise ContractError("refusal")
    text = msg.get("content")
    if (text is None or text == "") and msg.get("reasoning_content"):
        raise ContractError("reasoning-only")
    if text is None:
        raise ContractError("empty-content")
    if not isinstance(text, str):
        raise ContractError("non-text-content")
    return text


def _messages_text(obj):
    stop = obj.get("stop_reason")
    if stop == "max_tokens":
        raise ContractError("finish-length")
    if stop == "tool_use":
        raise ContractError("tool-call")
    if stop == "refusal":
        raise ContractError("refusal")
    if stop not in ("end_turn", "stop_sequence"):
        raise ContractError("incomplete-response")
    blocks = obj.get("content")
    if not isinstance(blocks, list):
        raise ContractError("non-text-content")
    parts = []
    for block in blocks:
        if not isinstance(block, dict):
            raise ContractError("non-text-content")
        if block.get("type") in ("tool_use", "server_tool_use"):
            raise ContractError("tool-call")
        if block.get("type") != "text" or not isinstance(block.get("text"), str):
            raise ContractError("non-text-content")
        parts.append(block["text"])
    return "".join(parts)


def _verdict(text):
    if not text.strip():
        raise ContractError("empty-content")
    if text.lstrip().startswith(("```", "~~~")):
        raise ContractError("fenced-json")
    # The frozen parser also rejects duplicate fields. Never persist parser error
    # messages (or chain a JSONDecodeError carrying the provider's document).
    error = None
    try:
        value = original.parse_json(text)
    except json.JSONDecodeError:
        error = "invalid-json"
    except ValueError as exc:
        error = "duplicate-verdict-field" if exc.args == ("duplicate keys",) else "invalid-json"
    except RecursionError:
        error = "invalid-json"
    if error:
        raise ContractError(error)
    if not isinstance(value, dict):
        raise ContractError("verdict-not-object")
    if value.keys() - {"worth_parallel", "reason"}:
        raise ContractError("unexpected-verdict-field")
    if not {"worth_parallel", "reason"} <= value.keys():
        raise ContractError("missing-verdict-field")
    if type(value["worth_parallel"]) is not bool:
        raise ContractError("worth-parallel-not-boolean")
    reason = value["reason"]
    if not isinstance(reason, str):
        raise ContractError("reason-not-string")
    if not reason.strip() or not reason.strip(_JS_TRIM):
        raise ContractError("reason-empty")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in reason):
        raise ContractError("reason-invalid-unicode")
    if len(reason.encode("utf-16-le")) // 2 > 500:
        raise ContractError("reason-over-500-utf16-units")
    return {"worth_parallel": value["worth_parallel"], "reason": reason}


class RevisedRoute(original.Route):
    def __init__(self, config, *, test_loopback=False):
        super().__init__(config, test_loopback=test_loopback)
        self.response_format = config.get("responseFormat", "text")
        if self.response_format not in ("text", "json_object"):
            raise ContractError("unsupported-response-format")
        if self.response_format == "json_object" and self.protocol != "openai-chat":
            raise ContractError("unsupported-response-format")
        self.public.update(contractVersion=CONTRACT_VERSION, responseFormat=self.response_format)
        self.identity = original.digest(original.compact(self.public))

    def request(self, canonical):
        if self.response_format == "json_object":
            system = canonical.get("system")
            if not isinstance(system, str) or "json" not in system.lower():
                raise ContractError("missing-json-instruction")
        request = super().request(canonical)
        if self.response_format == "json_object":
            payload = original.parse_json(request.data)
            payload["response_format"] = {"type": "json_object"}
            request.data = original.compact(payload)
        return request

    def response(self, obj):
        if not isinstance(obj, dict):
            raise ContractError("invalid-envelope")
        model = obj.get("model")
        if not isinstance(model, str) or model not in self.response_models:
            raise ContractError("unregistered-returned-model")
        text = _chat_text(obj) if self.protocol == "openai-chat" else _messages_text(obj)
        verdict = _verdict(text)
        response_id = obj.get("id")
        if response_id is not None and (
                not isinstance(response_id, str) or any(0xD800 <= ord(ch) <= 0xDFFF for ch in response_id)):
            raise ContractError("invalid-response-id")
        return {"id": response_id, "model": model,
                "content": [{"type": "text", "text": original.compact(verdict).decode("utf-8")}]}
