"""GLM-5.3 low metering for the network-isolated Nanobot SP runner."""

from decimal import Decimal
import gzip
import http.client
import json
import threading
import time

from adapters.glm_codex_bridge.protocol_bridge import ChatCollector, to_chat
from adapters.glm_codex_bridge.request_gate import HttpRequestGate, RequestGateClosed
from pilot_gateway import Meter, STREAM_INTERRUPTED, atomic, repeated_child_cycle, timestamp


class SharedProviderFailure(ValueError):
    pass


class GlmAdmission:
    def __init__(self, root):
        self.stop_file = root / "STOP"
        self.lock = threading.RLock()
        self.next_send = 0.0
        self.gate = HttpRequestGate(4, lock=self.lock, permitted=lambda _: not self.stop_file.exists())

    def stop(self, reason):
        with self.lock:
            if not self.stop_file.exists():
                atomic(self.stop_file, {"reason": reason})
            self.gate.notify()

    def defer(self, seconds):
        with self.lock:
            self.next_send = max(self.next_send, time.monotonic() + seconds)

    def wait(self):
        while not self.stop_file.exists():
            with self.lock:
                remaining = self.next_send - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 1))
        raise RequestGateClosed("Shared GLM admission is closed")


class GlmLowMeter(Meter):
    model = "glm-5.3"
    host = "open.bigmodel.cn"
    request_path = "/api/paas/v4/chat/completions"
    provider_wall_seconds = 650
    token_cap = 2_000_000

    def __init__(self, folder, private, relay, smoke, *, admission, max_usd=None, **kwargs):
        if max_usd is not None:
            raise ValueError("GLM uses CNY reference prices and the registered observed-token gate")
        self.admission = admission
        self.reasoning_by_calls = {}
        super().__init__(folder, private, relay, smoke, max_usd=None, http_slots=4, **kwargs)

    def wire_body(self, body, role):
        if body.get("tools") is None:
            body = {k: v for k, v in body.items() if k != "tools"}
        wire, _ = to_chat(super().wire_body(body, role), "chat")
        with self.lock:
            for message in wire["messages"]:
                calls = tuple(c["id"] for c in message.get("tool_calls") or [])
                if calls and calls in self.reasoning_by_calls and not message.get("reasoning_content"):
                    message["reasoning_content"] = self.reasoning_by_calls[calls]
        return wire

    def request_bound(self, raw, wire):
        return Decimal(0)

    def request(self, body, role):
        period = repeated_child_cycle(body.get("messages")) if role == "parent" else None
        if period:
            with self.lock:
                if self.stop is None:
                    self.stop = "repeated_tool_cycle_before_send"
                    self.event(dict(state="blocked-before-send", role=role, scope="cell", reason=self.stop,
                                    period=period, usage_unknown=False))
                    self.persist()
                    return 400, {"error": self.stop}
        return super().request(body, role)

    def _request(self, body, role):
        try:
            with self.admission.gate.acquire(str(self.folder)):
                self.admission.wait()
                return super()._request(body, role)
        except RequestGateClosed:
            self.event(dict(state="blocked-before-send", role=role, reason="shared-glm-gate-closed",
                            usage_unknown=False))
            return 400, {"error": "shared GLM admission closed before send"}

    def open_provider_connection(self, ident, role):
        for delay in (2, 5, 12, None):
            conn = http.client.HTTPSConnection(self.host, timeout=600)
            try:
                conn.connect()
                return conn
            except OSError as exc:
                conn.close()
                self.event(dict(id=ident, state="tls-connect-failure-before-http-send", role=role,
                                retry_delay_s=delay, error_type=type(exc).__name__, usage_unknown=False))
                if delay is None or self.admission.stop_file.exists():
                    raise
                time.sleep(delay)

    def read_provider_reply(self, reply, ident, role):
        if reply.status != 200:
            try:
                data = json.loads(reply.read(8192))
            except ValueError:
                data = {}
            error = data.get("error") if isinstance(data, dict) else None
            code = str(error.get("code", "")) if isinstance(error, dict) else ""
            if code == "1113" or reply.status in (401, 402, 403):
                reason = "provider-insufficient-balance" if code == "1113" or reply.status == 402 else "provider-auth"
                raise SharedProviderFailure(reason)
            if reply.status == 429:
                try:
                    seconds = float(reply.getheader("Retry-After", "60"))
                except (TypeError, ValueError):
                    seconds = 60
                seconds = min(600, max(30, seconds))
                self.admission.defer(seconds)
                self.event(dict(id=ident, role=role, state="provider-rate-cooldown", seconds=seconds))
            return {"error": {"http_status": reply.status, "code": code if code.isascii() and code.isdigit() else None}}

        collector = ChatCollector()
        with gzip.open(self.folder / ("provider-stream-" + ident + ".jsonl.gz"), "wb") as archive:
            for line in reply:
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    collector.done = True
                    break
                if data:
                    event = json.loads(data)
                    archive.write(data + b"\n")
                    error = event.get("error")
                    if isinstance(error, dict) and str(error.get("code")) == "1113":
                        raise SharedProviderFailure("provider-insufficient-balance")
                    collector.observe(event)
        if collector.normalized() is None:
            raise http.client.IncompleteRead(b"")
        return {"id": collector.id, "object": "chat.completion", "model": collector.model, "usage": collector.usage,
                "choices": [{"index": 0, "finish_reason": collector.finish, "message": collector.message()}]}

    def record_unknown(self, ident, role, status, error=None, *, local_reason=None):
        if isinstance(error, SharedProviderFailure) or status in (401, 402, 403):
            self.admission.stop(str(error) if isinstance(error, SharedProviderFailure) else f"provider-http-{status}")
            return super().record_unknown(ident, role, status, error)
        if status in (None, 200) and isinstance(error, (OSError, http.client.IncompleteRead)):
            local_reason = local_reason or STREAM_INTERRUPTED
        return super().record_unknown(ident, role, status, error, local_reason=local_reason)

    def settle(self, ident, role, status, data, bound, when):
        if status != 200:
            return self.record_unknown(ident, role, status)
        try:
            if data["model"] != self.model:
                raise SharedProviderFailure("provider-model-drift")
            usage = data["usage"]
            inputs, outputs = usage["prompt_tokens"], usage["completion_tokens"]
            details = usage.get("prompt_tokens_details") or {}
            cached = details.get("cached_tokens", usage.get("prompt_cache_hit_tokens"))
            if not all(type(n) is int and n >= 0 for n in (inputs, outputs)):
                raise ValueError("invalid token usage")
            if cached is not None and (type(cached) is not int or not 0 <= cached <= inputs):
                raise ValueError("invalid cache usage")
            reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
            if reasoning is not None and (type(reasoning) is not int or not 0 <= reasoning <= outputs):
                raise ValueError("invalid reasoning usage")
            message = data["choices"][0]["message"]
            ids = tuple(call["id"] for call in message.get("tool_calls") or [])
        except (IndexError, AttributeError, KeyError, TypeError, ValueError) as exc:
            return self.record_unknown(ident, role, status, exc)
        hit = cached or 0
        fee = Decimal((inputs - hit) * 8 + hit * 2 + outputs * 28) / 1_000_000
        with self.lock:
            if ids and message.get("reasoning_content"):
                self.reasoning_by_calls[ids] = message["reasoning_content"]
            self.pending.pop(ident)
            self.cost += fee
            self.counts["settled"] += 1
            self.usage.update(input=inputs, output=outputs, cache_hit=hit,
                              cache_unobserved_input=inputs if cached is None else 0,
                              reasoning=reasoning or 0)
            if self.usage["input"] + self.usage["output"] >= self.token_cap and self.stop is None:
                self.stop = "observed-token-cap"
            self.event(dict(id=ident, state="settled", role=role, status=status, model=self.model, usage=usage,
                            thinking_type="enabled", reasoning_effort="low", cost_cny_upper_bound=str(fee),
                            reasoning_observed=bool(message.get("reasoning_content") or reasoning)))
            self.persist()
        return status, data

    def persist(self):
        atomic(self.folder / "ledger.json", dict(time=timestamp(), provider="glm", model=self.model,
               thinking_type="enabled", reasoning_effort="low", sent=self.counts["sent"], settled=self.counts["settled"],
               unknown=self.counts["unknown"], before_send_failures=self.counts["before_send_failures"],
               unknown_by_reason=dict(self.unknown_by_reason), inflight=len(self.pending), peak_inflight=self.peak_inflight,
               http_slots=self.http_slots, max_requests=self.max_requests, slot_waits=self.counts["slot_waits"],
               slot_timeouts=self.counts["slot_timeouts"], tokens=dict(self.usage), stop=self.stop,
               child_stops=self.child_stops, estimated_cost_cny_upper_bound=str(self.cost), fee_is_invoice=False))
