"""Connect the V51 components to user-supplied workspaces and model endpoints."""
import hashlib
import json
import os
import threading
from dataclasses import replace
from urllib.request import Request, urlopen

from sempu.backend.live_capture_adapter import generation_provider_class
from sempu.frontend.narration_compression import provider_class as narration_provider
from sempu.frontend.narration_summary_live import build_compressor
from sempu.frontend.handshake_async_memory import (
    AsyncHandshakeMemory, SUMMARY_SCHEMA, SUMMARY_SYSTEM, SUMMARY_TOOL, normalize_memory_quotes,
)
from sempu.middleend.qwen_frontier_predictor import capture_execution_delta
from sempu.providers.openai_compat import OpenAICompatibleProvider
from sempu.runtime import AgentRuntime
from sempu.verification.output_guard import metadata_capture_allowed
from sempu.verification.output_guard_live import make_public_checker


def control_fields(state):
    names = ("step", "scope_id", "branch_id", "v2_frontier_handshake_reason",
             "v2_frontier_handshake_generation", "v2_frontier_committed_generation",
             "plan_expansion_count", "v2_expansion_count", "plan_validation_failures",
             "v2_post_join_watch_paths", "v2_post_join_followup_available")
    return {name: getattr(state, name) for name in names}


def summary_client(provider):
    base = os.environ.get("SEMPU_SUMMARY_BASE_URL", provider.base_url).rstrip("/")
    model = os.environ.get("SEMPU_SUMMARY_MODEL", provider.model)
    # A different service must receive its own credential.
    key = os.environ.get("SEMPU_SUMMARY_API_KEY", provider.api_key if base == provider.base_url else "")

    def summarize(body, snapshot):
        payload = {"model": model, "temperature": 0, "stream": False, "max_tokens": 3072,
                   "messages": [{"role": "system", "content": SUMMARY_SYSTEM},
                                {"role": "user", "content": json.dumps(body, ensure_ascii=False)}],
                   "tools": [{"type": "function", "function": {"name": SUMMARY_TOOL, "parameters": SUMMARY_SCHEMA}}],
                   "tool_choice": {"type": "function", "function": {"name": SUMMARY_TOOL}}}
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        request = Request(base + "/chat/completions", json.dumps(payload).encode(), headers)
        with urlopen(request, timeout=40) as response:
            message = json.load(response)["choices"][0]["message"]
        calls = message.get("tool_calls") or []
        if calls and (len(calls) != 1 or calls[0]["function"]["name"] != SUMMARY_TOOL):
            raise ValueError("invalid C4 summary tool call")
        raw = calls[0]["function"]["arguments"] if calls else message["content"]
        memory, _ = normalize_memory_quotes(json.loads(raw) if isinstance(raw, str) else raw, snapshot)
        return memory
    return summarize


class ProjectedView:
    """Only the dedicated root report request receives the H3 view."""
    def complete(self, state, tools, routing_context):
        report = not state.parent_task_id and {tool["function"]["name"] for tool in tools} == {"report_frontier_state"}
        if report:
            verified = self.root._v2_snapshot_for_h3_report(state)
            messages, meta = self.memory.build(state.messages, verified, control_fields(state), report_tools=tools)
            self.root.tracer.emit("handshake_projection", scope=state.scope_id, projection=meta)
            return super().complete(replace(state, messages=messages), tools, routing_context)
        turn = super().complete(state, tools, routing_context)
        if not state.parent_task_id and metadata_capture_allowed(turn, tools):
            capture_execution_delta(state.run_id, state.scope_id, turn.content or "", state.step)
        return turn


class NativeRuntime(AgentRuntime):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.depth == 0:
            self.provider.root = self
            self.provider.memory.root_runtime = self

    def _v2_after_tools(self, state, calls, results, node_id):
        pending = state.v2_frontier_handshake_pending
        generation = state.v2_frontier_handshake_generation
        result = super()._v2_after_tools(state, calls, results, node_id)
        if self.depth == 0 and pending and state.v2_frontier_committed_generation == generation:
            verified = self._v2_snapshot_for_h3_report(state)
            self.provider.memory.after_commit(state.messages, verified, control_fields(state), state.step)
        return result

    def run(self, task, **kwargs):
        try:
            return super().run(task, **kwargs)
        finally:
            if self.depth == 0:
                self.provider.memory.close()


def runtime_configuration(args, provider, tracer):
    def record(stream, row):
        tracer.emit("runtime_record", stream=stream, data=row)
    options = {}
    if os.environ.get("SEMPU_PUBLIC_CHECK") == "1":
        checker = args.workspace / "check.py"
        if not checker.is_file() or checker.is_symlink():
            raise ValueError("SEMPU_PUBLIC_CHECK=1 requires a public check.py in the workspace")
        options.update(output_guard=True, root_public_checker=make_public_checker(
            args.workspace, {"check.py": hashlib.sha256(checker.read_bytes()).hexdigest()}, {}, lambda: None, record))
    if args.parallel_v2 == "off" or args.provider == "deterministic-smoke":
        return AgentRuntime, provider, options
    if args.wire_api != "chat-completions":
        raise ValueError("The native handshake profile requires a chat-completions provider")
    base = os.environ.get("SEMPU_SUMMARY_BASE_URL", provider.base_url).rstrip("/")
    key = os.environ.get("SEMPU_SUMMARY_API_KEY", provider.api_key if base == provider.base_url else "")
    def auxiliary_wire(request, **kwargs):
        if key:
            request.add_header("Authorization", "Bearer " + key)
        return urlopen(request, **kwargs)
    local = threading.local()
    compressor = build_compressor(os.environ.get("SEMPU_SUMMARY_MODEL", provider.model),
        auxiliary_wire, record, local, threading.local(), endpoint=base + "/chat/completions")
    narrated = narration_provider(OpenAICompatibleProvider, compressor, record, lambda: getattr(local, "scope", None))
    narrated.record_wire = staticmethod(record)
    class RootProvider(ProjectedView, narrated):
        def fork(self, *, stream=None):
            if stream:
                raise ValueError("Streaming is unavailable on this transport")
            return narrated(self.base_url, self.model, self.api_key, self.timeout_seconds)
    projected = RootProvider(provider.base_url, provider.model, provider.api_key, provider.timeout_seconds)
    shadow = generation_provider_class(narrated, record, threading.local(), threading.local())
    options.update(fork_only_stable_prefix=True, handshake_speculation=True,
                   handshake_speculation_provider_factory=lambda: shadow(provider.base_url, provider.model,
                                                                        provider.api_key, provider.timeout_seconds),
                   handshake_speculation_wait_seconds=provider.timeout_seconds,
                   handshake_speculation_commit_observer=lambda state, turn: capture_execution_delta(
                       state.run_id, state.scope_id, turn.content or "", state.step))
    projected.memory = AsyncHandshakeMemory(summary_client(provider), record, every=4, max_input_chars=65536,
                                            restore_every=12, native_h3=True)
    return NativeRuntime, projected, options
