"""Cell-local metering for the four registered Nanobot pilots. No secret enters a solver."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import gzip
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import threading
import time
import uuid

MODEL = "deepseek-v4-pro"
HTTP_SLOTS = 16
MAX_CELL_REQUESTS = 1024
QUEUE_TIMEOUT = "provider_queue_timeout"
EMPTY_REPLY = "provider_empty_reply"
TRANSPORT_TIMEOUT = "provider_transport_timeout"
STREAM_INTERRUPTED = "provider_stream_interrupted"
REPETITIVE_HISTORY = "provider_repetitive_tool_history"
CHILD_RECOVERABLE = frozenset((EMPTY_REPLY, TRANSPORT_TIMEOUT, STREAM_INTERRUPTED))
CHILD_CYCLE = "repeated_child_tool_cycle"
REQUEST_LIMIT = "per-cell-request-limit-before-send"
BUDGET_LIMIT = "per-cell-budget-before-send"
TOOL_CYCLE_REPEATS = 5
TRANSIENT_HTTP = frozenset((408, 429, 500, 502, 503, 504))
CELL_FAILURES = {QUEUE_TIMEOUT, REPETITIVE_HISTORY, *CHILD_RECOVERABLE} | {f"provider-http-{code}" for code in TRANSIENT_HTTP}
PROVIDER_WALL_SECONDS = 180
D = Decimal
PEAK = (D(".044"), D("1.32"), D("3.96"))
MILLION = D(1000000)
CREDENTIAL = Path(os.environ.get("SEMPU_DEEPSEEK_ENV", "/dev/null"))


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def atomic(path, value):
    temp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    os.replace(temp, path)


def key():
    for line in CREDENTIAL.read_text(encoding="utf-8-sig").splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip() == "HARNESS_API_KEY" and value.strip():
            return value.strip().strip(chr(34) + chr(39))
    raise ValueError("DeepSeek credential unavailable")


def connect(relay):
    if not relay:
        return http.client.HTTPSConnection("api.deepseek.com", timeout=180)
    conn = http.client.HTTPSConnection("127.0.0.1", 19320, timeout=180)
    conn.set_tunnel("api.deepseek.com", port=443)
    return conn


def balance(private):
    for relay in (False, True):
        conn = connect(relay)
        try:
            conn.timeout = 12
            conn.request("GET", "/user/balance", headers={"Authorization": "Bearer " + private})
            reply = conn.getresponse()
            if reply.status == 200:
                body = json.loads(reply.read())
                if not body.get("is_available"):
                    raise ValueError("DeepSeek balance unavailable")
                return relay, {"checked": timestamp(), "is_available": True, "balances":
                              [{k: b[k] for k in ("currency", "total_balance")} for b in body["balance_infos"]]}
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
    raise RuntimeError("No working authenticated official balance route")


def is_queue_timeout(status, body):
    if status != 200 or not isinstance(body, dict) or body.keys() != {"error"}:
        return False
    error = body["error"]
    message = error.get("message") if isinstance(error, dict) else None
    return isinstance(message, str) and re.fullmatch(
        r"We were unable to start processing your request within the [0-9]+-second timeout limit\. Please try again later\.",
        message,
    ) is not None


def ledger_requires_shared_stop(ledger):
    local_unknown = sum(n for reason, n in ledger.get("unknown_by_reason", {}).items() if reason in CELL_FAILURES)
    return (bool(ledger["inflight"]) or ledger["sent"] != ledger["settled"] + ledger["unknown"]
            or ledger["unknown"] != local_unknown)


def deadline_for(sock, expired, seconds=PROVIDER_WALL_SECONDS):
    def interrupt():
        expired.set()
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    timer = threading.Timer(seconds, interrupt)
    timer.daemon = True
    timer.start()
    return timer


def repeated_child_cycle(messages):
    """Return the period of a repeated tail with identical bound tool results."""
    if not isinstance(messages, list):
        return None
    replies, turns = {}, []
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            break
        if msg.get("role") == "tool":
            call_id = msg.get("tool_call_id")
            if not isinstance(call_id, str) or call_id in replies or not isinstance(msg.get("content"), str):
                break
            replies[call_id] = msg["content"]
            continue
        calls = msg.get("tool_calls")
        if msg.get("role") != "assistant" or not isinstance(calls, list) or not calls or not replies:
            break
        turn = []
        try:
            for call in calls:
                function = call["function"]
                arguments = function["arguments"]
                if isinstance(arguments, str):
                    arguments = json.loads(arguments)
                turn.append((function["name"], json.dumps(arguments, sort_keys=True),
                             replies.pop(call["id"])))
        except (KeyError, TypeError, ValueError):
            break
        if replies:
            break
        turns.append(turn)
        if len(turns) == 3 * TOOL_CYCLE_REPEATS:
            break
    for period in (1, 2, 3):
        size = period * TOOL_CYCLE_REPEATS
        if len(turns) >= size and turns[:size] == turns[:period] * TOOL_CYCLE_REPEATS:
            return period
    return None


class Meter:
    model = MODEL
    request_path = "/chat/completions"
    provider_wall_seconds = PROVIDER_WALL_SECONDS

    def __init__(self, folder, private, relay, smoke, *, http_slots=HTTP_SLOTS,
                 max_requests=MAX_CELL_REQUESTS, max_usd=D("3"), isolate_child_failures=False):
        self.folder, self.private, self.relay, self.smoke = folder, private, relay, smoke
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(http_slots)
        self.http_slots = http_slots
        self.max_requests = max_requests
        self.max_usd = max_usd
        self.peak_inflight = 0
        self.pending, self.cost, self.timed_cost = {}, D(0), D(0)
        self.connecting = 0
        self.counts, self.usage = Counter(), Counter()
        self.unknown_by_reason = Counter()
        self.isolate_child_failures = isolate_child_failures
        self.child_stops = {}
        self.stop = None
        self.persist()

    def persist(self):
        atomic(self.folder / "ledger.json", {"time": timestamp(), "sent": self.counts["sent"],
               "settled": self.counts["settled"], "unknown": self.counts["unknown"],
               "before_send_failures": self.counts["before_send_failures"],
               "unknown_by_reason": dict(self.unknown_by_reason),
               "inflight": len(self.pending), "peak_inflight": self.peak_inflight,
               "http_slots": self.http_slots, "max_requests": self.max_requests,
               "max_usd": str(self.max_usd) if self.max_usd is not None else None,
               "slot_waits": self.counts["slot_waits"], "slot_timeouts": self.counts["slot_timeouts"],
               "known_peak_usd": str(self.cost),
               "known_time_rate_usd": str(self.timed_cost), "tokens": dict(self.usage),
               "child_stops": self.child_stops, "stop": self.stop})

    def event(self, value):
        with self.lock, (self.folder / "requests.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps(dict(time=timestamp(), **value)) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def offline_message(self, body, role):
        return {"role":"assistant","content":"Offline transport check."}

    def offline_reply(self, body, role):
        message = self.offline_message(body, role)
        return {"id":"offline", "object":"chat.completion", "created":int(time.time()), "model":self.model,
                "choices":[{"index":0, "message":message,
                            "finish_reason":"tool_calls" if message.get("tool_calls") else "stop"}],
                "usage":{"prompt_tokens":10, "completion_tokens":3, "total_tokens":13,
                         "prompt_cache_hit_tokens":0, "prompt_cache_miss_tokens":10}}

    def open_provider_connection(self, ident, role):
        conn = connect(self.relay)
        try:
            conn.connect()
        except Exception:
            conn.close()
            raise
        return conn

    def read_provider_reply(self, reply, ident, role):
        return json.loads(reply.read())

    def upstream_admission(self):
        pass

    def record_unknown(self, ident, role, status, error=None, *, local_reason=None):
        cell_only = local_reason is not None
        child_only = (self.isolate_child_failures and role.startswith("child-")
                      and status in (None, 200) and local_reason in CHILD_RECOVERABLE)
        reason = local_reason or ("provider-http-" + str(status) if status else "transport-unknown")
        with self.lock:
            self.pending.pop(ident)
            self.counts["unknown"] += 1
            self.unknown_by_reason[reason] += 1
            if child_only:
                self.child_stops.setdefault(role, reason)
            elif not cell_only or self.stop is None:
                self.stop = reason
            self.event(dict(id=ident, state="unknown", role=role, status=status, reason=reason,
                            scope="child" if child_only else "cell" if cell_only else "batch",
                            error_type=type(error).__name__ if error else None))
            stop_path = self.folder.parent/"SHARED-STOP.json"
            if not cell_only and not stop_path.exists():
                atomic(stop_path, {"reason":reason,"id":ident})
            self.persist()
        # A terminal response avoids an automatic client retry of an admitted request.
        if child_only:
            return 400, {"error": reason + "; child admission closed"}
        return 400, {"error":reason + "; trial admission closed" if cell_only
                    else "usage unknown; batch admission stopped"}

    def request(self, body, role):
        if self.isolate_child_failures and role.startswith("child-"):
            period = repeated_child_cycle(body.get("messages", []))
            with self.lock:
                if not self.stop and not (self.folder.parent/"SHARED-STOP.json").exists():
                    if period:
                        self.child_stops.setdefault(role, CHILD_CYCLE)
                    if role in self.child_stops:
                        reason = self.child_stops[role]
                        self.event(dict(state="blocked-before-send", role=role, scope="child",
                                        reason=reason, period=period, usage_unknown=False))
                        self.persist()
                        return 400, {"error": reason + "; child admission closed"}
        if not self.slots.acquire(blocking=False):
            with self.lock:
                self.counts["slot_waits"] += 1
                self.persist()
            if not self.slots.acquire(timeout=20):
                with self.lock:
                    self.counts["slot_timeouts"] += 1
                    self.persist()
                return 503, {"error": "HTTP slot wait expired before upstream send"}
        try:
            with self.lock:
                if role in self.child_stops:
                    reason = self.child_stops[role]
                    self.event(dict(state="blocked-before-send", role=role, scope="child", reason=reason,
                                    usage_unknown=False))
                    return 400, {"error": reason + "; child admission closed"}
            return self._request(body, role)
        finally:
            self.slots.release()

    def wire_body(self, body, role):
        if body.get("model") != self.model or body.get("stream") or body.get("n", 1) != 1:
            raise ValueError("unregistered model, streaming or n")
        if any(t.get("type") != "function" for t in body.get("tools", [])):
            raise ValueError("unregistered tool type")
        if body.get("thinking", {"type":"disabled"}) != {"type":"disabled"} or "reasoning_effort" in body:
            raise ValueError("unexpected thinking mode")
        body = {**body, "thinking": {"type": "disabled"}}
        if role == "critic":
            body.pop("chat_template_kwargs", None)
        control_name = {"bound-report":"sp_report_frontier", "offer-decision":"choose_execution_mode_v2"}.get(role)
        if control_name:
            tools = body.get("tools", [])
            choice = {"type":"function", "function":{"name":control_name}}
            if ([t["function"]["name"] for t in tools] != [control_name] or body.get("tool_choice") != choice):
                raise ValueError("unregistered control wire shape")
        limit = 1536 if control_name or role == "frontier-report" else 512 if role == "critic" else 8192
        if type(body.get("max_tokens")) is not int or not 0 < body["max_tokens"] <= limit:
            raise ValueError("unexpected output bound")
        return body

    def request_bound(self, raw, wire):
        return (min(1048576, 2 * len(raw) + 8192) * PEAK[1] + wire["max_tokens"] * PEAK[2]) / MILLION

    def _request(self, body, role):
        try:
            wire = self.wire_body(body, role)
        except (ValueError, KeyError, TypeError) as exc:
            return 400, {"error": str(exc) if type(exc) is ValueError else "invalid request shape"}
        raw = json.dumps(wire, ensure_ascii=False).encode()
        bound = self.request_bound(raw, wire)
        ident = uuid.uuid4().hex
        with self.lock:
            if self.stop or (self.folder.parent/"SHARED-STOP.json").exists():
                return 400, {"error": "admission closed"}
            if self.counts["sent"] + self.connecting >= self.max_requests:
                self.stop = REQUEST_LIMIT
                self.persist()
                return 429, {"error": self.stop}
            if self.max_usd is not None and self.cost + sum(self.pending.values()) + bound > self.max_usd:
                self.stop = BUDGET_LIMIT
                self.persist()
                return 400, {"error": self.stop}
            with gzip.open(self.folder / (ident + ".request.json.gz"), "wb") as f:
                f.write(raw)
            self.pending[ident] = bound
            self.peak_inflight = max(self.peak_inflight, len(self.pending))
            self.connecting += 1
            self.persist()
        def begin_send():
            with self.lock:
                self.connecting -= 1
                if (self.stop not in (None, REQUEST_LIMIT, BUDGET_LIMIT) or role in self.child_stops
                        or (self.folder.parent/"SHARED-STOP.json").exists()):
                    self.pending.pop(ident)
                    self.event(dict(id=ident, state="blocked-before-send", role=role, reason="admission closed",
                                    phase="before-request-write", usage_unknown=False))
                    self.persist()
                    return False
                self.counts["sent"] += 1
                self.event(dict(id=ident, state="sent", role=role, bound_usd=str(bound),
                                wire_sha256=hashlib.sha256(raw).hexdigest()))
                self.persist()
                return True
        status = None
        started = False
        phase = "connecting"
        expired = threading.Event()
        try:
            when = datetime.now(timezone.utc)
            if self.smoke:
                phase = "recording-admission"
                started = begin_send()
                if not started:
                    return 400, {"error": "admission closed"}
                phase = "offline-fixture"
                data = self.offline_reply(wire, role)
                status = 200
            else:
                phase = "waiting-provider-admission"
                self.upstream_admission()
                phase = "connecting"
                conn = self.open_provider_connection(ident, role)
                timer = None
                try:
                    timer = deadline_for(conn.sock, expired, seconds=self.provider_wall_seconds)
                    phase = "recording-admission"
                    started = begin_send()
                    if not started:
                        return 400, {"error": "admission closed"}
                    phase = "writing-request"
                    conn.request("POST", self.request_path, raw, {"Authorization":"Bearer "+self.private,
                                 "Content-Type":"application/json"})
                    phase = "waiting-headers"
                    reply = conn.getresponse()
                    status = reply.status
                    self.event(dict(id=ident, state="provider-response-status", role=role, status=status))
                    phase = "reading-response"
                    data = self.read_provider_reply(reply, ident, role)
                finally:
                    if timer is not None:
                        timer.cancel()
                    conn.close()
            with gzip.open(self.folder / (ident+".response.json.gz"), "wb") as f:
                f.write(json.dumps(data, ensure_ascii=False).encode())
        except Exception as error:
            if phase == "recording-admission":
                raise
            if not started:
                reason = ("provider_admission_closed_before_send" if phase == "waiting-provider-admission"
                          else "provider_connection_failed_before_send")
                with self.lock:
                    self.connecting -= 1
                    self.pending.pop(ident)
                    self.counts["before_send_failures"] += 1
                    self.stop = reason
                    self.event(dict(id=ident, state="blocked-before-send", role=role, reason=reason, phase=phase,
                                    error_type=type(error).__name__, usage_unknown=False))
                    stop_path = self.folder.parent/"SHARED-STOP.json"
                    if not stop_path.exists():
                        atomic(stop_path, {"reason": reason, "id": ident})
                    self.persist()
                return 400, {"error": reason}
            self.event(dict(id=ident, state="provider-transport-interrupted", role=role,
                            status=status, phase=phase, error_type=type(error).__name__))
            local_reason = None
            if status in TRANSIENT_HTTP:
                local_reason = f"provider-http-{status}"
            elif status in (None, 200) and (expired.is_set() or isinstance(error, TimeoutError)):
                local_reason = TRANSPORT_TIMEOUT
            return self.record_unknown(ident, role, status, error, local_reason=local_reason)
        if status in TRANSIENT_HTTP:
            return self.record_unknown(ident, role, status, local_reason=f"provider-http-{status}")
        if is_queue_timeout(status, data):
            return self.record_unknown(ident, role, status, local_reason=QUEUE_TIMEOUT)
        if status == 200 and data is None:
            return self.record_unknown(ident, role, status, local_reason=TRANSPORT_TIMEOUT if expired.is_set() else EMPTY_REPLY)
        return self.settle(ident, role, status, data, bound, when)

    def settle(self, ident, role, status, data, bound, when):
        try:
            u = data["usage"]
            hit, miss, out = u["prompt_cache_hit_tokens"], u["prompt_cache_miss_tokens"], u["completion_tokens"]
            if status != 200 or not all(type(n) is int and n >= 0 for n in (hit,miss,out)) or hit+miss != u["prompt_tokens"]:
                raise ValueError("unsettled provider usage")
        except (ValueError, KeyError, TypeError) as error:
            return self.record_unknown(ident, role, status, error)
        cost = sum(n*r for n,r in zip((hit,miss,out), PEAK))/MILLION
        now = datetime.now(timezone.utc)
        def peak(t):
            return t.weekday()<5 and (1<=t.hour<4 or 6<=t.hour<10)
        rate = 1 if peak(when) or peak(now) else D(".5")
        with self.lock:
            self.cost += cost
            self.timed_cost += cost*rate
            self.usage.update(input=hit+miss, output=out, cache_hit=hit)
            self.counts["settled"] += 1
            self.pending.pop(ident)
            self.event(dict(id=ident,state="settled",role=role,status=status,usage=u,peak_usd=str(cost),
                            time_rate_usd=str(cost*rate),model=data.get("model")))
            if self.max_usd is not None and (cost > bound or self.cost > self.max_usd):
                self.stop = "reservation invariant failed"
                atomic(self.folder.parent/"SHARED-STOP.json", {"reason":self.stop})
            self.persist()
        return status, data


class LocalHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            role = self.headers.get("X-Pilot-Role","parent")
            if self.path == "/critic/v1/chat/completions":
                role = "critic"
            elif self.path != "/v1/chat/completions" or not (
                role in ("parent","frontier-report","bound-report","offer-decision") or role.startswith("child-")
            ):
                raise ValueError("invalid route")
            length = int(self.headers["Content-Length"])
            if not 0 < length < 8*1024*1024:
                raise ValueError("unexpected request size")
            code, value = self.server.meter.request(json.loads(self.rfile.read(length)), role)
        except (ValueError, KeyError, TypeError):
            code, value = 400, {"error":"invalid pilot request"}
        raw = json.dumps(value).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError) as failure:
            # The provider request was already accounted for. Delivery to the
            # local relay is a separate failure and cannot change settlement.
            with self.server.meter.lock:
                self.server.meter.event(dict(state="meter_reply_client_disconnected", role=role,
                                             local_status=code, error_type=type(failure).__name__))


class LocalServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = False
    request_queue_size = 64
