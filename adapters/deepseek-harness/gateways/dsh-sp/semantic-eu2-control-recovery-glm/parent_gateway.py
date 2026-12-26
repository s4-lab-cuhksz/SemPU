"""Relay the frozen December 1 local Messages contract to GLM Chat low."""

import argparse
from collections import Counter
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
from http.client import HTTPException, HTTPSConnection
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
import gzip
import json
import os
from pathlib import Path
import re
import sys
from threading import Lock, RLock
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[2]
FROZEN = HERE.parent / "semantic-eu2-deepseek-control-recovery"
MODEL = "glm-5.3"
UPSTREAM = "https://open.bigmodel.cn/api/paas/v4/chat/completions"
PROVIDER = {"url": UPSTREAM, "model": MODEL, "thinking": {"type": "enabled"}, "reasoning_effort": "low"}
CREDENTIAL = Path(os.environ.get("SEMPU_GLM_ENV", "/dev/null"))
HTTP_LIMIT = 4
OUTPUT_LIMIT = 32768
TOKEN_LIMIT = 2_000_000
RESPONSE_LIMIT = 32 * 1024 * 1024
COST_PER_MILLION = {"uncached_input": 8, "cached_input": 2, "output": 28}
_worker = Lock()


def load(name, path):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


frozen = load("frozen_dec01_glm_messages", FROZEN / "parent_gateway.py")
boundary = load("dec01_glm_control_menu", FROZEN / "messages_menu.py")
bridge = load("glm_dec01_chat_bridge", PROJECT / "gateways/glm_codex_bridge/protocol_bridge.py")
loops = load("glm_dec01_loop_guard", PROJECT / "gateways/loop_guard.py")


def load_frozen_dependency(name, path):
    # The handler and relay share a ContextVar containing the admitted ticket.
    if path == FROZEN / "messages_menu.py":
        return boundary
    return load(name, path)


frozen.load = load_frozen_dependency


def packed(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def credential():
    values = {}
    for line in CREDENTIAL.read_text(encoding="utf-8-sig").splitlines():
        name, equals, value = line.strip().partition("=")
        if equals and not name.startswith("#"):
            values[name.strip()] = value.strip().strip('"').strip("'")
    if (values.get("HARNESS_MODEL"), values.get("HARNESS_THINKING_TYPE"),
            values.get("HARNESS_REASONING_EFFORT")) != (MODEL, "enabled", "low"):
        raise ValueError("GLM credential configuration differs from registration")
    key = values.get("HARNESS_API_KEY")
    if not key or key.startswith("${"):
        raise ValueError("GLM credential missing")
    return key


class MessagesReply(BytesIO):
    def __init__(self, raw, streaming):
        super().__init__(raw)
        self.status = 200
        self.headers = {"Content-Type": "text/event-stream" if streaming else "application/json"}


class ProviderFailure(ValueError):
    def __init__(self, reason, status=502, *, shared=False):
        super().__init__(reason)
        self.status = status
        self.shared = shared


class GlmUpstream:
    def __init__(self, root, trial, key, stop_file, connection_factory, open_provider):
        self.folder = root.parent / "glm-provider"
        self.folder.mkdir(mode=0o700)
        self.trial = trial
        self.key = key
        self.stop_file = stop_file
        self.connection_factory = connection_factory
        self.open_provider = open_provider
        self.lock = RLock()
        self.counts = Counter()
        self.tokens = Counter()
        self.pending = set()
        self.cost = Decimal(0)
        self.reasoning = {}
        self.stop = None
        self._persist()

    def _persist(self):
        value = dict(provider=PROVIDER, trial=self.trial, currency="CNY", sent=self.counts["sent"],
                     settled=self.counts["settled"], unknown=self.counts["unknown"], pending=sorted(self.pending),
                     inflight=len(self.pending),
                     blocked_before_send=self.counts["blocked_before_send"], local_stop_reason=self.stop,
                     http_slots=HTTP_LIMIT, observed_token_limit=TOKEN_LIMIT, tokens=dict(self.tokens),
                     estimated_cost_cny_upper_bound=str(self.cost), fee_is_invoice=False,
                     price_cny_per_million=COST_PER_MILLION)
        tmp = self.folder / ".ledger.tmp"
        tmp.write_bytes(packed(value) + b"\n")
        tmp.replace(self.folder / "ledger.json")

    def _event(self, name, ticket, **fields):
        with self.lock, (self.folder / "requests.jsonl").open("ab") as handle:
            handle.write(packed(dict(type=name, time=time.time(), request_id=ticket, trial_id=self.trial, **fields)) + b"\n")

    def _shared_stop(self, reason):
        try:
            fd = os.open(self.stop_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(reason + "\n")

    def _admit(self):
        if self.stop_file.exists():
            raise ProviderFailure("shared-provider-admission-closed", 503)
        if self.stop:
            raise ProviderFailure(self.stop, 503)

    @staticmethod
    def _chat_error_results(payload, messages):
        results = [(part.get("tool_use_id"), part.get("is_error") is True)
                   for message in payload["messages"] if message.get("role") != "assistant"
                   for part in (message["content"] if isinstance(message.get("content"), list) else [])
                   if part.get("type") == "tool_result"]
        translated = [message for message in messages if message.get("role") == "tool"]
        if [ident for ident, _ in results] != [message.get("tool_call_id") for message in translated]:
            raise ValueError("Local tool result history changed during translation")
        for (_, is_error), message in zip(results, translated):
            if is_error:
                message["content"] = "[DSH tool result: error]\n" + message["content"]

    def _translate(self, payload):
        if payload.get("model") != frozen.MODEL or payload.get("thinking") != {"type": "disabled"}:
            raise ValueError("Unexpected local Messages compatibility contract")
        request = {**payload, "model": MODEL}
        req, registry = bridge.to_chat(request, "anthropic")
        self._chat_error_results(payload, req["messages"])
        req["max_tokens"] = min(req["max_tokens"], OUTPUT_LIMIT)
        if req["max_tokens"] < 1:
            raise ValueError("Invalid GLM output limit")
        with self.lock:
            for message in req["messages"]:
                ids = tuple(call["id"] for call in message.get("tool_calls") or [])
                if ids in self.reasoning and not message.get("reasoning_content"):
                    message["reasoning_content"] = self.reasoning[ids]
        if loops.same_tail(payload, False):
            with self.lock:
                self.stop = self.stop or "six-consecutive-identical-turns"
            raise ProviderFailure(self.stop, 400)
        return req, registry

    def _connect(self, ticket):
        host = urlsplit(UPSTREAM).hostname
        for delay in (2, 5, 12, None):
            conn = self.connection_factory(host, timeout=600)
            try:
                conn.connect()
            except OSError as error:
                conn.close()
                self._event("provider-connect-failure-before-send", ticket, retry_delay_s=delay,
                            error_type=type(error).__name__, provider_send=False)
                if delay is None:
                    raise ProviderFailure("provider-connect-failure-before-send", 502) from error
                self._admit()
                time.sleep(delay)
                self._admit()
            else:
                return conn

    def _collect(self, response, ticket):
        if response.status != 200:
            code = None
            try:
                data = json.loads(response.read(8192))
                code = str(data.get("error", {}).get("code"))
            except (AttributeError, ValueError, OSError):
                pass
            if code == "1113" or response.status == 402:
                raise ProviderFailure("provider-insufficient-balance", 402, shared=True)
            if response.status in {401, 403}:
                raise ProviderFailure("provider-auth", response.status, shared=True)
            raise ProviderFailure(f"provider-http-{response.status}", response.status)
        if "text/event-stream" not in response.headers.get("Content-Type", "").lower():
            raise ProviderFailure("provider-non-stream-response")
        collector = bridge.ChatCollector()
        total = 0
        with gzip.open(self.folder / (ticket + ".sse.gz"), "xb") as archive:
            while True:
                line = response.readline(RESPONSE_LIMIT - total + 1)
                if not line:
                    break
                total += len(line)
                if total > RESPONSE_LIMIT:
                    raise ProviderFailure("provider-response-limit")
                archive.write(line)
                if not line.startswith(b"data:"):
                    continue
                content = line[5:].strip()
                if content == b"[DONE]":
                    collector.done = True
                    break
                if content:
                    value = json.loads(content)
                    error = value.get("error")
                    if isinstance(error, dict) and str(error.get("code")) == "1113":
                        raise ProviderFailure("provider-insufficient-balance", 402, shared=True)
                    if value.get("model") is not None and value["model"] != MODEL:
                        raise ProviderFailure("provider-model-drift", shared=True)
                    collector.observe(value)
        if collector.model != MODEL:
            if collector.model is None:
                raise ProviderFailure("provider-model-unobserved")
            raise ProviderFailure("provider-model-drift", shared=True)
        usage = collector.normalized()
        if usage is None:
            raise ProviderFailure("provider-response-incomplete")
        return collector, usage

    def _settle(self, ticket, collector, usage):
        inp, out, cached = (usage[k] for k in ("input_tokens", "output_tokens", "cache_tokens"))
        hit = cached or 0
        reasoning = usage["reasoning_tokens"]
        if (cached is not None and type(cached) is not int) or (
                reasoning is not None and (type(reasoning) is not int or not 0 <= reasoning <= out)):
            raise ProviderFailure("provider-invalid-token-usage")
        calls = collector.message().get("tool_calls", [])
        ids = tuple(call["id"] for call in calls)
        fee = Decimal((inp - hit) * 8 + hit * 2 + out * 28) / 1_000_000
        with self.lock:
            self.pending.remove(ticket)
            self.counts["settled"] += 1
            self.cost += fee
            self.tokens.update(input=inp, output=out, cache_hit=hit,
                               cache_unobserved_input=inp if cached is None else 0, reasoning=reasoning or 0)
            if ids and all(ids) and collector.reasoning:
                self.reasoning[ids] = collector.reasoning
            if self.tokens["input"] + self.tokens["output"] >= TOKEN_LIMIT:
                self.stop = self.stop or "observed-token-cap"
            self._event("settled", ticket, model=collector.model, provider_request_id=collector.id,
                        thinking_type="enabled", reasoning_effort="low",
                        finish_reason=collector.finish, usage=usage, cost_cny_upper_bound=str(fee))
            self._persist()

    @staticmethod
    def _reply(collector, usage, registry, streaming):
        # The frozen local Messages contract has thinking disabled. Keep GLM
        # reasoning in the private upstream archive and tool-call history cache.
        # Emit raw arguments so the local menu can reject invalid or unoffered
        # calls using the original ID.
        calls = collector.message().get("tool_calls", [])
        content = [{"type": "text", "text": collector.text}] if collector.text else []
        stop = "max_tokens" if collector.finish == "length" else "tool_use" if calls else "end_turn"
        cache = usage["cache_tokens"]
        counts = {"input_tokens": usage["input_tokens"] - (cache or 0), "output_tokens": usage["output_tokens"]}
        if cache is not None:
            counts.update(cache_read_input_tokens=cache, cache_creation_input_tokens=0)
        message = {"id": collector.id or bridge.identifier("msg"), "type": "message", "role": "assistant",
                   "model": frozen.MODEL, "content": content, "stop_reason": stop, "stop_sequence": None,
                   "usage": counts}
        raw_calls = []
        for call in calls:
            fn = call["function"]
            name = registry.get(fn["name"], {}).get("name", fn["name"])
            raw_calls.append(({"type": "tool_use", "id": call["id"], "name": name, "input": {}}, fn["arguments"]))
        if not streaming:
            for block, raw in raw_calls:
                content.append({**block, "input": json.loads(raw)})
            return MessagesReply(packed(message), False)
        frames = list(bridge.anthropic_events(message))
        for index, (block, raw) in enumerate(raw_calls, start=len(content)):
            frames[-2:-2] = [
                {"type": "content_block_start", "index": index, "content_block": block},
                {"type": "content_block_delta", "index": index,
                 "delta": {"type": "input_json_delta", "partial_json": raw}},
                {"type": "content_block_stop", "index": index},
            ]
        return MessagesReply(b"".join(boundary.native.event(frame) for frame in frames), True)

    def __call__(self, request, *args, **kwargs):
        slot = boundary.CURRENT.get()
        if (request.full_url != boundary.native.URL or slot is None or not slot.request_id
                or request.get_method() != "POST" or not request.data):
            raise ValueError("Unregistered compatibility request")
        ticket = slot.request_id
        conn = None
        dispatched = False
        try:
            self._admit()
            payload = json.loads(request.data)
            body, registry = self._translate(payload)
            session = (payload.get("dsh_session_log") or {}).get("session") or {}
            data = packed(body)
            if self.open_provider is None:
                conn = self._connect(ticket)
            with self.lock:
                self._admit()
                self.pending.add(ticket)
                self.counts["sent"] += 1
                dispatched = True
                self._event("sent", ticket, endpoint=UPSTREAM, model=MODEL, thinking=body["thinking"],
                            thinking_type=body["thinking"]["type"], reasoning_effort=body["reasoning_effort"],
                            request_sha256=sha256(data).hexdigest(),
                            tools=[item["function"]["name"] for item in body.get("tools", [])],
                            tool_choice=body.get("tool_choice"), dsh_session_id=session.get("id"),
                            dsh_parent_session_id=session.get("parentSession"), max_tokens=body["max_tokens"],
                            history_tool_result_ids=[item.get("tool_call_id") for item in body["messages"]
                                                     if item["role"] == "tool"])
                self._persist()
            headers = {"Authorization": "Bearer " + self.key, "Content-Type": "application/json",
                       "Accept": "text/event-stream"}
            if self.open_provider is None:
                conn.request("POST", urlsplit(UPSTREAM).path, data, headers)
                reply = conn.getresponse()
            else:
                reply = self.open_provider(Request(UPSTREAM, data, headers, method="POST"), timeout=600)
            with reply as response:
                collector, usage = self._collect(response, ticket)
            self._settle(ticket, collector, usage)
            if collector.finish not in {"stop", "tool_calls", "length"}:
                with self.lock:
                    self.stop = self.stop or "provider-non-success-finish"
                raise ProviderFailure("provider-non-success-finish")
            return self._reply(collector, usage, registry, payload.get("stream") is True)
        except (ValueError, OSError, HTTPException, KeyError, TypeError, AttributeError, RecursionError) as error:
            reason = str(error) if isinstance(error, ProviderFailure) else type(error).__name__
            status = error.status if isinstance(error, ProviderFailure) else 502
            with self.lock:
                if isinstance(error, ProviderFailure) and error.shared:
                    self._shared_stop(reason)
                if ticket in self.pending:
                    self.pending.remove(ticket)
                    self.counts["unknown"] += 1
                    self.stop = self.stop or reason
                    self._event("unknown", ticket, reason=reason, status=status)
                elif not dispatched:
                    self.counts["blocked_before_send"] += 1
                    self._event("blocked-before-send", ticket, reason=reason, status=status)
                else:
                    self._event("reply-failed-after-settlement", ticket, reason=reason, status=status)
                self._persist()
            raise HTTPError(request.full_url, status, reason, {},
                            BytesIO(packed({"error": {"message": reason}}))) from None
        finally:
            if conn is not None:
                conn.close()


@contextmanager
def configured(args, key, *, shared_root=None, connection_factory=HTTPSConnection, open_provider=None):
    root = Path(args.root).resolve()
    if (not key or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}", args.trial)
            or root.parent.name != args.trial):
        raise ValueError("Expected an isolated, registered GLM trial")
    shared = Path(shared_root).resolve(strict=True) if shared_root is not None else root.parents[1]
    if not shared.is_dir() or shared not in root.parents:
        raise ValueError("The shared HTTP pool must be inside the registered batch")
    if not _worker.acquire(blocking=False):
        raise RuntimeError("Run each trial gateway in its own process")
    original_slots, original_install, original_path = frozen.HTTP_SLOTS, frozen.install_pool, sys.path[:]
    stop = shared / "PROVIDER-STOP"
    try:
        upstream = GlmUpstream(root, args.trial, key, stop, connection_factory, open_provider)
        frozen.HTTP_SLOTS = HTTP_LIMIT
        frozen.install_pool = lambda study: original_install(shared)
        with frozen.configured(args, "local-placeholder-only", open_upstream=upstream) as (server, identity):
            parent = server.RequestHandlerClass

            class Handler(parent):
                def do_POST(self):
                    if stop.exists():
                        return self.answer(503, {"error": "shared-provider-admission-closed"})
                    return super().do_POST()

            server.RequestHandlerClass = Handler
            yield server, identity, upstream
    finally:
        frozen.HTTP_SLOTS, frozen.install_pool = original_slots, original_install
        sys.path[:] = original_path
        _worker.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("config", "trial", "task", "arm", "root", "receipt"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--shared-root")
    args = parser.parse_args()
    shared = Path(args.shared_root).resolve() if args.shared_root else Path(args.root).resolve().parents[1]
    manifest = json.loads((shared / "manifest.json").read_bytes())
    if (args.arm != "B" or manifest.get("provider") != PROVIDER
            or (manifest.get("task_checks", {}).get(args.task) or {}).get("trial") != args.trial):
        parser.error("GLM route and trial must match registration")
    receipt = Path(args.receipt)
    if receipt.exists():
        raise FileExistsError("Gateway receipt already exists")
    with configured(args, credential(), shared_root=shared) as (server, identity, upstream):
        value = {"url": server.url, "trial": args.trial, "task": args.task, "arm": args.arm,
                 "model": frozen.MODEL, "mode": "deepseek-disabled", "protocol": "anthropic-messages",
                 "budgetBinding": server.shared.binding, "criticIdentity": identity, "provider": PROVIDER,
                 "providerLedger": str(upstream.folder / "ledger.json")}
        fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(packed(value) + b"\n")
            out.flush()
            os.fsync(out.fileno())
        server.serve_forever()


if __name__ == "__main__":
    main()
