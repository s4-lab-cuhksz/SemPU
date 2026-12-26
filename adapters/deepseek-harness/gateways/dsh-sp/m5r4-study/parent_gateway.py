"""One release-event recheck when the accepting parent's settled request still owns a slot."""
from decimal import Decimal
import hmac
import importlib.util
from pathlib import Path
import re
import time

path = Path(__file__).resolve().parents[1]/"m5r2-gateway/parent_gateway.py"
spec = importlib.util.spec_from_file_location("m5r4_meter", path)
meter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(meter)


def dispatch_snapshot(server, trial, session, timeout=.35):
    gate = server.request_gate
    with gate.condition:
        first = meter.capacity_view(server, trial)
        if (first["reason"] != "less-than-two-http-slots" or
                Decimal(first["availableUsd"]) < 2 * Decimal(first["perChildReserveUsd"])):
            return first
        owned = [s for s, _ in gate.holders.values()
                 if s.trial_id == trial and getattr(s, "actor_session", None) == session and s.request_id]
        with server.shared.connect() as db:
            closing = [s for s in owned if db.execute(
                "SELECT state FROM parent_calls WHERE trial=? AND ticket=?", (trial, s.request_id)
            ).fetchone() == ("settled",)]
        if not closing:
            return first
        started = time.monotonic()
        gate.condition.wait_for(lambda: any(s.released for s in closing) or gate.closed, timeout=timeout)
        result = meter.capacity_view(server, trial)
        server.budget.receipt(dict(type="dispatch-release-recheck", trial_id=trial,
            ownerSession=session, tickets=[s.request_id for s in closing], first=first, final=result,
            sawRelease=any(s.released for s in closing), waitedMs=round((time.monotonic()-started)*1000,3)))
        return result


class Handler(meter.ParentHandler):
    def forward_with_slot(self, trial, payload, slot):
        session = (payload.get("dsh_session_log") or {}).get("session") or {}
        slot.actor_session = session.get("id")
        return super().forward_with_slot(trial, payload, slot)

    def do_GET(self):
        parts = self.path.split("/")
        if len(parts)!=5 or parts[2:4]!=["anthropic","dispatch-capacity"]:
            return super().do_GET()
        identity = self.server.identity
        if (not identity or not hmac.compare_digest(parts[1].encode(),identity[1].encode())
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}",parts[4])):
            return self.answer(403, {"error":"inactive-or-invalid-identity"})
        return self.answer(200, dispatch_snapshot(self.server,identity[0],parts[4]))


meter.base.ParentHandler = Handler
ParentGateway = meter.ParentGateway
if __name__ == "__main__":
    meter.base.main()
