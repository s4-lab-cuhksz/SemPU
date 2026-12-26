"""Host-only M5R1 Critic gateway. The evidence directory belongs to the host."""
from __future__ import annotations

import argparse
from decimal import Decimal
import hmac
from http.client import HTTPException, IncompleteRead
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import re
import secrets
import sqlite3
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

from contract import ContractError, RevisedRoute, original


# The versioned parent launcher imports these four names for its shared ledger
# and its independent reconstruction of the Critic registration.
Route = RevisedRoute
compact = original.compact
parse_json = original.parse_json
digest = original.digest
MAX_RESPONSE_BYTES = 1024 * 1024
FINISH_REASONS = {
    "stop", "length", "tool_calls", "function_call", "content_filter",
    "insufficient_system_resource", "end_turn", "max_tokens", "stop_sequence",
    "tool_use", "pause_turn", "refusal", "model_context_window_exceeded",
}


def private_write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "posix":
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    except OSError:
        path.unlink(missing_ok=True)
        raise


class Ledger(original.Ledger):
    def __init__(self, config):
        super().__init__(config)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS critic_audit (
                audit_ref TEXT PRIMARY KEY, trial TEXT NOT NULL, ordinal INTEGER, metadata TEXT NOT NULL)""")

    @staticmethod
    def _record(db, meta):
        db.execute("""INSERT INTO critic_audit VALUES (?, ?, ?, ?)
                      ON CONFLICT(audit_ref) DO UPDATE SET metadata=excluded.metadata""",
                   (meta["auditRef"], meta["trial"], meta["ordinal"], compact(meta).decode()))

    def record(self, meta):
        with self.connect() as db:
            self._record(db, meta)

    def complete(self, meta, meter, save_manifest):
        # One transaction settles the original reservation and publishes the audit
        # reference. Evidence I/O has its own outcome and cannot erase known usage.
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            trial, ordinal = meta["trial"], meta["ordinal"]
            row = db.execute("SELECT state,held FROM calls WHERE trial=? AND ordinal=?",
                             (trial, ordinal)).fetchone()
            if row is None or row[0] != "reserved":
                raise RuntimeError("missing live reservation")
            if meter and meter[1] > Decimal(row[1]):
                meta["billingState"] = "rate-bound-exceeded"
                if meta["code"] != "evidence-write-failed":
                    fail(meta, "rate-bound-exceeded")
            # Do not commit a valid vote to the index until both artifacts
            # exist. An I/O error still commits the full known usage and cost.
            try:
                save_manifest(meta)
            except OSError:
                fail(meta, "evidence-write-failed")
            db.execute("""UPDATE calls SET state=?, cost=?, usage=?, diagnostic=?, http=?,
                          provider_body=?, returned_model=? WHERE trial=? AND ordinal=?""",
                       (meta["billingState"], meta["costUsd"], compact(meta["usage"]).decode(),
                        meta["code"], meta["httpStatus"], meta["responseSha256"],
                        meta["returnedModel"], trial, ordinal))
            self._record(db, meta)

def fail(meta, code):
    meta.update(code=code, diagnostic=code, voteValid=False, worthParallel=None)


def audit_start(server):
    return {
        "schema": "m5r1-critic-evidence/1", "auditRef": secrets.token_hex(16),
        "trial": server.trial, "ordinal": None, "decisionKey": None,
        "routeSha256": server.route.identity, "systemSha256": server.rubric,
        "protocol": server.route.protocol, "model": server.route.model,
        "requestSha256": None, "outboundSha256": None, "responseSha256": None,
        "retainedBytes": 0, "retainedSha256": None, "bodyFile": None,
        "responseComplete": False, "truncated": False, "httpStatus": None,
        "returnedModel": None, "finishReason": None, "meterDiagnostic": None,
        "providerDiagnostic": None, "usage": None, "costUsd": None,
        "billingState": "not-sent", "voteValid": False, "worthParallel": None, "code": None, "diagnostic": None,
    }


def receive(response):
    """Return bounded bytes, including prefixes from broken HTTP bodies."""
    data = bytearray()
    error = None
    try:
        while len(data) <= MAX_RESPONSE_BYTES:
            chunk = response.read(min(65536, MAX_RESPONSE_BYTES + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
    except IncompleteRead as exc:
        data.extend(exc.partial[:MAX_RESPONSE_BYTES + 1 - len(data)])
        error = "response-incomplete-read"
    except (TimeoutError, OSError, HTTPException):
        error = "response-incomplete-read"
    if len(data) > MAX_RESPONSE_BYTES:
        return bytes(data[:MAX_RESPONSE_BYTES]), "response-too-large"
    # read(size) may return EOF without IncompleteRead even when the peer
    # promised additional bytes. A syntactically valid prefix is still partial.
    declared = response.getheader("Content-Length")
    if declared is not None and not response.getheader("Transfer-Encoding"):
        if not re.fullmatch(r"[0-9]{1,20}", declared.strip()):
            error = "response-framing-invalid"
        elif int(declared) != len(data):
            error = "response-incomplete-read"
    return bytes(data), error


def finish_reason(protocol, obj):
    if protocol == "anthropic-messages":
        value = obj.get("stop_reason")
    else:
        choices = obj.get("choices")
        choice = choices[0] if isinstance(choices, list) and len(choices) == 1 else None
        value = choice.get("finish_reason") if isinstance(choice, dict) else None
    if value is None:
        return None
    return value if isinstance(value, str) and value in FINISH_REASONS else "other"


def meter_response(route, obj):
    if not isinstance(obj.get("usage"), dict):
        return None, "usage-missing"
    try:
        return route.meter(obj), None
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        labels = {"unknown cache tier": "usage-cache-tier-unknown",
                  "inconsistent cache counters": "usage-cache-inconsistent",
                  "unknown or additional billed usage": "usage-additional-billed"}
        return None, labels.get(str(exc), "usage-invalid")


def public_usage(protocol, usage):
    """Expose provider-compatible token counters, with no arbitrary extensions."""
    keys = (("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
            if protocol == "anthropic-messages" else
            ("prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens"))
    result = {key: usage[key] for key in keys if type(usage.get(key)) is int and usage[key] >= 0}
    details = usage.get("prompt_tokens_details")
    if protocol == "openai-chat" and isinstance(details, dict) and type(details.get("cached_tokens")) is int:
        result["prompt_tokens_details"] = {"cached_tokens": details["cached_tokens"]}
    return result


def classify(route, meta, body):
    http = meta["httpStatus"]
    http_error = f"provider-http-{http}" if http != 200 else None
    try:
        obj = parse_json(body)
    except (ValueError, RecursionError):
        fail(meta, http_error or "response-envelope-json")
        return None, None
    if not isinstance(obj, dict):
        fail(meta, http_error or "response-envelope-not-object")
        return None, None
    meta["finishReason"] = finish_reason(route.protocol, obj)
    reported = obj.get("model")
    if isinstance(reported, str) and reported in route.response_models:
        meta["returnedModel"] = reported
    elif http == 200 or reported is not None:
        meta["meterDiagnostic"] = "unregistered-returned-model"
        fail(meta, http_error or "unregistered-returned-model")
        return None, None
    meter, meta["meterDiagnostic"] = meter_response(route, obj)
    if meter is not None:
        meta.update(billingState="settled", usage=meter[0], costUsd=str(meter[1]))
    if http_error or meter is None:
        fail(meta, http_error or meta["meterDiagnostic"])
        return meter, None
    try:
        answer = route.response(obj)
    except ContractError as exc:
        fail(meta, exc.code)
        return meter, None
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        fail(meta, "response-contract-invalid")
        return meter, None
    answer["usage"] = public_usage(route.protocol, obj["usage"])
    answer["auditRef"] = meta["auditRef"]
    worth = parse_json(answer["content"][0]["text"])["worth_parallel"]
    meta.update(code="completed", diagnostic="completed", voteValid=True, worthParallel=worth)
    return meter, answer


class CriticRouter(ThreadingHTTPServer):
    def __init__(self, config, trial, root, intent_root, *, test_loopback=False):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}", trial):
            raise ValueError("invalid trial identity")
        self.route = Route(config["route"], test_loopback=test_loopback)
        self.rubric = config["systemSha256"]
        if not re.fullmatch("[0-9a-f]{64}", self.rubric):
            raise ValueError("a frozen system hash is required")
        self.trial = trial
        self.intent_root = Path(intent_root)
        self.ledger = Ledger(config["budget"])
        self.root = Path(root)
        root_path = self.root.resolve()
        intent_path = self.intent_root.resolve()
        if root_path == intent_path or intent_path in root_path.parents:
            raise ValueError("choose a host-owned root outside the actor's intent directory")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.evidence = self.root / "critic-evidence"
        self.evidence.mkdir(mode=0o700)
        self.ledger.claim_trial(trial, self.route, self.rubric)
        private_write(self.root / "critic-route.json", compact({
            "route": self.route.public, "routeSha256": self.route.identity, "trial": trial,
            "systemSha256": self.rubric, "budget": config["budget"],
        }))
        self.capability = secrets.token_urlsafe(32)
        self.opener = build_opener(ProxyHandler({}), original.NoFollow())
        super().__init__(("127.0.0.1", 0), CriticHandler)
        self.url = f"http://127.0.0.1:{self.server_port}/{self.capability}/anthropic/v1/messages"


PRE_SEND_CODES = {
    "mode mismatch": "mode-mismatch", "unregistered local Critic body": "request-contract-invalid",
    "unregistered rubric": "rubric-mismatch", "unregistered messages": "messages-invalid",
    "unregistered envelope": "envelope-invalid", "unregistered decision": "decision-invalid",
    "unregistered targets": "targets-invalid", "missing protected intent": "intent-missing",
    "intent mismatch": "intent-mismatch", "missing host provider credential": "credential-missing",
    "duplicate keys": "request-duplicate-keys",
    "parent unknown usage blocks admission": "parent-usage-unknown",
    "unknown usage or bound breach blocks admission": "critic-admission-closed",
    "upstream authentication or account blocked": "provider-account-blocked",
    "out-of-order decision": "ordinal-out-of-order",
    "Critic budget exhausted before send": "critic-budget-exhausted",
    "request-size-invalid": "request-size-invalid", "request-short-read": "request-short-read",
}


class CriticHandler(original.CriticHandler):
    def error_reply(self, status, meta):
        self.answer(status, {"error": meta["code"], "code": meta["code"],
                             "auditRef": meta["auditRef"], "billingState": meta["billingState"]})

    def save_manifest(self, meta):
        private_write(self.server.evidence / (meta["auditRef"] + ".json"), compact(meta))

    def reject(self, meta, status, code):
        fail(meta, code)
        try:
            self.save_manifest(meta)
        except OSError:
            meta["providerDiagnostic"] = code
            fail(meta, "evidence-write-failed")
        try:
            self.server.ledger.record(meta)
        except sqlite3.Error:
            pass  # The host manifest independently identifies this unsent attempt.
        self.error_reply(status, meta)

    def do_POST(self):
        server = self.server
        if (not hmac.compare_digest(self.path.encode(), f"/{server.capability}/anthropic/v1/messages".encode())
                or self.headers.get("x-semserve-role") != "critic"):
            self.answer(403, {"error": "inactive-critic", "code": "inactive-critic",
                              "auditRef": None, "billingState": "not-sent"})
            return
        meta = audit_start(server)
        stage_code = "request-invalid"
        try:
            n = int(self.headers["Content-Length"])
            if not 0 < n < 1024 * 1024:
                raise ValueError("request-size-invalid")
            raw = self.rfile.read(n)
            meta["requestSha256"] = digest(raw)
            if len(raw) != n:
                raise ValueError("request-short-read")
            canonical, key, ordinal = original.check_intent(raw, server.intent_root, server.rubric, server.route)
            meta.update(ordinal=ordinal, decisionKey=key)
            stage_code = "route-request-invalid"
            request = server.route.request(canonical)
            meta["outboundSha256"] = digest(request.data)
            # Persist the identity before dispatch so an interrupted request can
            # be joined to the original reservation even if the body is partial.
            stage_code = "audit-registration-failed"
            meta.update(code="admission-pending", diagnostic="admission-pending", billingState="pending")
            server.ledger.record(meta)
            stage_code = "reservation-failed"
            server.ledger.reserve(server.trial, ordinal, key, meta["requestSha256"], server.route, meta["outboundSha256"])
        except (ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error, RecursionError) as exc:
            meta["billingState"] = "not-sent"
            if isinstance(exc, sqlite3.IntegrityError) and stage_code == "reservation-failed":
                code = "duplicate-decision"
            elif isinstance(exc, ContractError):
                code = exc.code
            else:
                code = PRE_SEND_CODES.get(str(exc), stage_code)
            self.reject(meta, 409, code)
            return

        meter = answer = body = None
        meta["billingState"] = "unknown"
        try:
            try:
                response = server.opener.open(request, timeout=60)
            except HTTPError as exc:
                response = exc
            with response:
                meta["httpStatus"] = response.code
                body, error = receive(response)
            if error:
                meta["truncated"] = True
                fail(meta, error)
            else:
                meta.update(responseComplete=True, responseSha256=digest(body))
                meter, answer = classify(server.route, meta, body)
        except (OSError, HTTPException) as exc:
            timeout = isinstance(exc, TimeoutError) or (isinstance(exc, URLError) and isinstance(exc.reason, TimeoutError))
            fail(meta, "transport-timeout" if timeout else "transport-error")

        meta["providerDiagnostic"] = meta["code"]
        if body is not None:
            name = meta["auditRef"] + ".body"
            try:
                private_write(server.evidence / name, body)
                meta.update(bodyFile=name, retainedBytes=len(body), retainedSha256=digest(body))
            except OSError:
                fail(meta, "evidence-write-failed")
        try:
            server.ledger.complete(meta, meter, self.save_manifest)
        except (sqlite3.Error, RuntimeError):
            meta["billingState"] = "pending"
            fail(meta, "ledger-settlement-failed")
            try:
                # A transaction may have failed after the sidecar was synced.
                # Keep the observed meter and mark the uncommitted settlement.
                recovery = server.evidence / (meta["auditRef"] + ".pending")
                private_write(recovery, compact(meta))
                os.replace(recovery, server.evidence / (meta["auditRef"] + ".json"))
            except OSError:
                pass
            self.error_reply(503, meta)
            return
        if not meta["voteValid"]:
            http = meta["httpStatus"]
            self.error_reply(http if http in (401, 402, 403, 429) else 502, meta)
            return
        self.answer(200, answer)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("config", "trial", "task", "root", "intent-root", "receipt"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--arm", choices=("B",), required=True)
    args = parser.parse_args()
    with CriticRouter(parse_json(Path(args.config).read_bytes()), args.trial, args.root, args.intent_root) as server:
        receipt = {"trial": server.trial, "task": args.task, "arm": args.arm, "url": server.url,
                   "model": server.route.model, "protocol": server.route.protocol,
                   "routeSha256": server.route.identity, "systemSha256": server.rubric,
                   "mode": server.route.mode, "budgetBinding": server.ledger.binding}
        private_write(Path(args.receipt), compact(receipt))
        server.serve_forever()


if __name__ == "__main__":
    main()
