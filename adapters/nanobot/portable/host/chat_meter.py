"""Configurable non-streaming Chat Completions transport for the isolated SP cell."""

from decimal import Decimal
import http.client
from urllib.parse import urlsplit

from pilot_gateway import Meter, MILLION, atomic


MODE_FIELDS = {"thinking", "enable_thinking", "reasoning_effort", "chat_template_kwargs"}
SAMPLING_FIELDS = {"temperature", "top_p", "presence_penalty", "frequency_penalty"}
CONTROL_NAMES = {"bound-report": "sp_report_frontier", "offer-decision": "choose_execution_mode_v2"}


class ChatMeter(Meter):
    def __init__(self, folder, secret, profile, *, offline=False, **limits):
        self.model = profile["model"]
        self.accepted_models = {self.model, *profile.get("response_model_aliases", [])}
        self.endpoint = urlsplit(profile["endpoint"])
        if (not isinstance(self.model, str) or not self.model.strip()
                or self.endpoint.scheme != "https" or not self.endpoint.hostname
                or self.endpoint.username or self.endpoint.password or self.endpoint.query
                or self.endpoint.fragment or not self.endpoint.path.endswith("/chat/completions")):
            raise ValueError("Register a model and a credential-free HTTPS Chat Completions endpoint")
        self.request_path = self.endpoint.path
        self.mode_fields = profile.get("mode_fields", {})
        if not isinstance(self.mode_fields, dict) or self.mode_fields.keys() - MODE_FIELDS:
            raise ValueError("Unrecognized provider mode fields")
        self.max_output_field = profile.get("max_output_field", "max_tokens")
        if self.max_output_field not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("Unrecognized provider output bound field")
        self.omit_sampling_fields = profile.get("omit_sampling_fields", False)
        if type(self.omit_sampling_fields) is not bool:
            raise ValueError("omit_sampling_fields must be Boolean")
        self.max_context = profile["context_window_tokens"]
        self.max_output = profile["max_output_tokens"]
        if (any(type(v) is not int or v <= 0 for v in (self.max_context, self.max_output))
                or self.max_output > min(32768, self.max_context)):
            raise ValueError("Register valid context and output ceilings")
        self.rates = tuple(Decimal(str(profile["rates_usd_per_million"][k])) for k in ("cache", "input", "output"))
        if any(not r.is_finite() or r < 0 for r in self.rates) or self.rates[0] > self.rates[1]:
            raise ValueError("Register valid cache, input and output rates")
        if not offline and not secret:
            raise ValueError("Set the API key on the host")
        super().__init__(folder, secret, False, offline, **limits)

    def wire_body(self, body, role):
        if body.get("model") != self.model or body.get("stream") or body.get("n", 1) != 1:
            raise ValueError("Unregistered model, streaming mode or choice count")
        if not isinstance(body.get("messages"), list):
            raise ValueError("Expected Chat Completions message history")
        tools = body.get("tools") or []
        if any(t.get("type") != "function" for t in tools):
            raise ValueError("Unregistered tool type")
        control = CONTROL_NAMES.get(role)
        if control:
            choice = {"type": "function", "function": {"name": control}}
            if [t["function"]["name"] for t in tools] != [control] or body.get("tool_choice") != choice:
                raise ValueError("Named control call does not match the registered turn")
        ceiling = 1536 if control or role == "frontier-report" else 512 if role == "critic" else self.max_output
        requested = body.get("max_tokens")
        if type(requested) is not int or requested <= 0 or "max_completion_tokens" in body:
            raise ValueError("Expected a positive client output bound")
        omitted = MODE_FIELDS | {"max_tokens"}
        if self.omit_sampling_fields:
            omitted |= SAMPLING_FIELDS
        wire = {k: v for k, v in body.items() if k not in omitted and v is not None}
        wire.update(self.mode_fields)
        wire[self.max_output_field] = min(requested, ceiling, self.max_output)
        return wire

    def request_bound(self, raw, wire):
        # Charge the entire registered context at the uncached rate for admission.
        return (self.max_context * self.rates[1] + wire[self.max_output_field] * self.rates[2]) / MILLION

    def open_provider_connection(self, ident, role):
        connection = http.client.HTTPSConnection(self.endpoint.hostname, self.endpoint.port, timeout=180)
        try:
            connection.connect()
        except Exception:
            connection.close()
            raise
        return connection

    def settle(self, ident, role, status, data, bound, when):
        try:
            usage = data["usage"]
            prompt, output = usage["prompt_tokens"], usage["completion_tokens"]
            details = usage.get("prompt_tokens_details") or {}
            cached = details.get("cached_tokens", usage.get("prompt_cache_hit_tokens"))
            if (status != 200 or data.get("model") not in self.accepted_models
                    or any(type(v) is not int or v < 0 for v in (prompt, output))
                    or (cached is not None and (type(cached) is not int or not 0 <= cached <= prompt))):
                raise ValueError("Unverified model or unsettled provider usage")
        except (KeyError, ValueError, TypeError, AttributeError) as failure:
            return self.record_unknown(ident, role, status, failure)
        billable_hit = cached if cached is not None else 0
        cost = (billable_hit * self.rates[0] + (prompt - billable_hit)*self.rates[1]
                + output*self.rates[2]) / MILLION
        with self.lock:
            self.cost += cost
            self.timed_cost += cost
            self.usage.update(input=prompt, output=output)
            if cached is None:
                self.counts["cache_usage_missing"] += 1
            else:
                self.usage.update(cache_hit=cached)
            self.counts["settled"] += 1
            self.pending.pop(ident)
            self.event(dict(id=ident, state="settled", role=role, status=status, usage=usage,
                            cache_usage_reported=cached is not None, cost_estimate_usd=str(cost),
                            model=data["model"]))
            if self.max_usd is not None and (cost > bound or self.cost > self.max_usd):
                self.stop = "reservation invariant failed"
                atomic(self.folder.parent / "SHARED-STOP.json", {"reason": self.stop})
            self.persist()
        return status, data
