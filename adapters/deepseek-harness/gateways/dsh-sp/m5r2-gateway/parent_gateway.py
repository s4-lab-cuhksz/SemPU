"""Meter concurrent DSH requests against the same shared, atomic M5-R1 ledger."""
from decimal import Decimal
import hmac
import importlib.util
from pathlib import Path
import time
import uuid

from gateway import Ledger


previous = Path(__file__).resolve().parents[1] / "m5-plugin" / "parent_gateway.py"
spec = importlib.util.spec_from_file_location("m5r2_frozen_parent", previous)
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)

CONTEXT = 1_048_576
OUTPUT = 32_768
ENVELOPE = 256 * 1024
MILLION = Decimal(1_000_000)
REVISION = "m5r2-text-wire/1"


def reservation(size, output, text_profile=True):
    if type(size) is not int or size <= 0 or type(output) is not int or not 0 < output <= OUTPUT:
        raise ValueError("invalid reservation size or output")
    # Incoming bytes here are the normalized UTF-8 entity actually sent upstream.
    # Reuse the frozen M3 all-miss text envelope. Other input modalities, opaque
    # provider features or extensions have no text-byte bound and retain R1's ceiling.
    maximum = min(CONTEXT, 2 * size + 8192) if text_profile else CONTEXT
    return maximum, (maximum * Decimal("1.32") + output * Decimal("3.96")) / MILLION


def text_only(value):
    return isinstance(value, str) or (
        isinstance(value, list) and all(isinstance(b, dict) and
        set(b) == {"type", "text"} and b["type"] == "text" and isinstance(b["text"], str)
        for b in value))


def native_text(payload):
    allowed_top = {"model", "messages", "system", "max_tokens", "stream", "thinking",
                   "tools", "dsh_plugin_packages", "dsh_session_log"}
    if (set(payload) - allowed_top or payload.get("model") != "deepseek-v4-pro"
            or payload.get("thinking") != {"type":"disabled"} or not text_only(payload.get("system", ""))
            or not isinstance(payload.get("messages"), list)):
        return False
    for tool in payload.get("tools") or []:
        if (not isinstance(tool, dict) or set(tool) - {"name","description","input_schema"}
                or not isinstance(tool.get("input_schema"), dict)):
            return False
    for message in payload["messages"]:
        if (not isinstance(message, dict) or set(message) != {"role","content"} or
                message["role"] not in ("user", "assistant")):
            return False
        parts = message["content"]
        if text_only(parts):
            continue
        if not isinstance(parts, list):
            return False
        for part in parts:
            if not isinstance(part, dict):
                return False
            if text_only([part]):
                continue
            if (part.get("type") == "tool_use" and set(part) == {"type","id","name","input"}
                    and isinstance(part["input"], dict) and isinstance(part["name"], str)
                    and isinstance(part["id"], str)):
                continue
            if (part.get("type") == "tool_result" and set(part) <= {"type","tool_use_id","content","is_error"}
                    and isinstance(part.get("tool_use_id"), str) and text_only(part.get("content"))):
                continue
            return False
    return True


def capacity_view(server, trial):
    budget = server.budget
    with budget.lock, server.shared.connect() as db:
        db.execute("BEGIN")
        gate = server.request_gate.snapshot()
        remaining = max(0, min(gate["capacity"] - gate["inflight"],
                                gate["per_trial_capacity"] - gate["inflight_by_trial"].get(trial, 0))
                                - gate["queued"])
        rows = db.execute("SELECT trial,state,held,cost FROM parent_calls").fetchall()
        def exposure(rows):
            return sum((Decimal(cost if state == "settled" else held)
                        for _,state,held,cost in rows), Decimal(0))
        budget_left = min(server.shared.parent_batch - exposure(rows), server.shared.parent_trial -
                          exposure(row for row in rows if row[0] == trial))
        child_hold = reservation(ENVELOPE, OUTPUT)[1]
        unknown = any(row[1] == "unknown" for row in rows) or db.execute(
            "SELECT 1 FROM calls WHERE state IN ('unknown','rate-bound-exceeded') OR http IN (401,402,403) LIMIT 1"
        ).fetchone() is not None
        reason = ("unknown-or-account-closed" if unknown else
                  "admission-closed" if gate["closed"] or not server.request_permitted(trial) else
                  "less-than-two-http-slots" if remaining < 2 else
                  "insufficient-unreserved-budget" if budget_left < 2 * child_hold else "pair-fits")
        return dict(schema="dsh-sp-capacity/1", trial=trial, budgetBinding=server.shared.binding,
                    checkedAtUnixMs=int(time.time()*1000), canOverlapTwo=reason=="pair-fits",
                    availableSlots=remaining, availableUsd=str(budget_left), envelopeBytes=ENVELOPE,
                    maxOutputTokens=OUTPUT, perChildReserveUsd=str(child_hold), reason=reason,
                    reservationPolicy=REVISION)


class ParentBudget(base.ParentBudget):
    def snapshot(self):
        row = super().snapshot()
        row["reservation_basis"] = REVISION
        return row

    def reserve(self, trial, payload_bytes=None, output_limit=OUTPUT):
        if trial not in self.allowed:
            raise RuntimeError("unregistered parent request")
        eligible = getattr(self.context, "text_profile", False)
        upper, held = reservation(payload_bytes, output_limit, eligible)
        ticket = uuid.uuid4().hex
        with self.changed:
            while True:
                if self.stopped or trial in self.blocked_trials or (self.root/"STOP").exists():
                    raise RuntimeError("closed parent admission")
                try:
                    self.shared.parent_reserve(trial, ticket, held)
                except RuntimeError as error:
                    exhausted = str(error) == "parent allocation exhausted before send"
                    if not exhausted or not self.pending or self.unknown_count:
                        self.block(trial, "uniform-cost-admission-cap" if exhausted else "shared-admission-closed")
                        raise
                    self.changed.wait(timeout=1)
                    continue
                break
            self.pending[ticket] = held
            self.owners[ticket] = trial
            self.bounds[ticket] = dict(input_token_bound=upper, output_token_bound=output_limit)
            self.sent_count += 1
            self.request_counts[trial] += 1
            self.receipt(dict(type="reserved", request_id=ticket, trial_id=trial,
                              reserved_peak_usd=float(held), **self.bounds[ticket],
                              normalized_body_bytes=payload_bytes, reservation_policy=REVISION,
                              text_profile=eligible))
            self.persist()
            return ticket


class ParentHandler(base.ParentHandler):
    def forward_with_slot(self, trial, payload, slot):
        self.server.budget.context.text_profile = native_text(payload)
        try:
            return super().forward_with_slot(trial, payload, slot)
        finally:
            del self.server.budget.context.text_profile

    def do_GET(self):
        parts = self.path.split("/")
        if len(parts) != 4 or parts[0] or parts[2:] != ["anthropic", "capacity"]:
            return self.answer(404, {"error":"unregistered-path"})
        identity = self.server.identity
        if not identity or not hmac.compare_digest(parts[1].encode(), identity[1].encode()):
            return self.answer(403, {"error":"inactive-trial"})
        return self.answer(200, capacity_view(self.server, identity[0]))


# Rebind just the classes constructed by the frozen CLI in this module instance.
# Its TLS restrictions, opaque capability, shared budget, stream/usage validation,
# per-trial two-slot gate and request receipts retain their registered behavior.
base.ParentHandler = ParentHandler
base.ParentBudget = ParentBudget
ParentGateway = base.ParentGateway

if __name__ == "__main__":
    base.main()
