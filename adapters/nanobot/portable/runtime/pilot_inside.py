"""Real Nanobot AgentLoop in a networkless cell. A loopback relay reaches only its metered socket."""
import asyncio
from contextvars import ContextVar
from dataclasses import replace
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import threading
import time

from nanobot.agent.hook import CompositeHook
from nanobot.agent.loop import AgentLoop
from nanobot.agent.subagent import SubagentManager
from nanobot.bus.queue import MessageBus
from nanobot.config.loader import set_config_path
from nanobot.providers.openai_compat_provider import OpenAICompatProvider
from delivery_wave import DeliveryWave, ParentSubmission
from live_frontier import NanobotValuePredictor, ParentFrontier
from frontier_handshake import HandshakeFrontier, VERSION
from control_turns import (CODEX_POLICY_VERSION, DELIVERY_POLICY_VERSION, EVIDENCE_POLICY_VERSION,
                           READINESS_POLICIES, ControlFrontier,
                           FixedPositivePredictor, VERSION as CONTROL_VERSION)
from parent_history import RegisteredHistory
from public_verification import VerificationClient

CASE = Path("/case")
CONFIG = json.loads(Path("/config.json").read_bytes())
ROLE = ContextVar("role", default="parent")
# The host owns the provider deadline. Both local readers must outlast it,
# including the time the request spends waiting for a shared gateway slot.
RELAY_TIMEOUT_SECONDS = 1800
SDK_TIMEOUT_SECONDS = RELAY_TIMEOUT_SECONDS + 30


def event(name, **fields):
    with (CASE/"native.jsonl").open("a") as f:
        f.write(json.dumps(dict(event=name, clock=time.time(), **fields), ensure_ascii=False)+"\n")


class SocketHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/meter/socket")


class Forward(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        c = SocketHTTP("localhost", timeout=RELAY_TIMEOUT_SECONDS)
        role = self.headers.get("X-Pilot-Role","parent")
        phase = "forward_request"
        try:
            c.request("POST", self.path, self.rfile.read(int(self.headers["Content-Length"])),
                      {"Content-Type":"application/json", "X-Pilot-Role":role})
            phase = "read_meter_response"
            r = c.getresponse()
            code, raw = r.status, r.read()
        except (OSError, http.client.HTTPException) as failure:
            event("meter_relay_interrupted", phase=phase, role=role, error_type=type(failure).__name__)
            # The host still owns request settlement. A terminal local error
            # prevents a retry of a request that could already have been sent.
            code = 400
            raw = json.dumps({"error":{"message":"Local meter relay interrupted; inspect the host request ledger.",
                                       "type":"meter_relay_interrupted"}}).encode()
        finally:
            c.close()
        try:
            self.send_response(code)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError) as failure:
            event("meter_relay_client_disconnected", role=role, status=code, error_type=type(failure).__name__)


class MeteredProvider(OpenAICompatProvider):
    # The same native nonstreaming fallback for both arms provides an atomic usage receipt.
    async def chat_stream(self, *, on_content_delta=None, on_thinking_delta=None,
                          on_tool_call_delta=None, **kwargs):
        response = await self.chat(**kwargs)
        if on_content_delta and response.content:
            await on_content_delta(response.content)
        return response

    def _opencode_affinity_headers(self, provider_context):
        return {**(super()._opencode_affinity_headers(provider_context) or {}), "X-Pilot-Role": ROLE.get()}


class CellHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64


async def main():
    guard = CONFIG.get("public_input_guard")
    if guard:
        frozen = guard["bind_read_only"]
        aliases = (Path("/app"), CASE/"parent")
        for alias in aliases:
            for name in frozen:
                if not os.statvfs(alias/name).f_flag & os.ST_RDONLY:
                    raise ValueError(f"Frozen input lacks a read-only mount: {alias/name}")
        event("frozen_public_inputs_ready", count=len(frozen), aliases=len(aliases))
    set_config_path(Path("/tmp/nanobot/config.json"))
    server = CellHTTPServer(("127.0.0.1",0), Forward)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    url = "http://127.0.0.1:"+str(server.server_port)
    os.environ["NANOBOT_OPENAI_COMPAT_TIMEOUT_S"] = str(SDK_TIMEOUT_SECONDS)
    provider = MeteredProvider(api_key="cell-local", api_base=url+"/v1", default_model=CONFIG["model"],
                               extra_body={"thinking":{"type":"disabled"}},api_type="chat_completions")
    provider.generation = replace(provider.generation, temperature=0, max_tokens=32768)
    bus = MessageBus()
    root, task, sid = Path("/app"), CONFIG["instruction"], CONFIG["attempt"]
    loop = AgentLoop(bus=bus, provider=provider, workspace=root, model=CONFIG["model"], max_iterations=100,
                     max_concurrent_subagents=2, context_window_tokens=128000, restrict_to_workspace=True)
    original_child = SubagentManager._run_subagent
    async def traced_child(manager, task_id, task, label, origin, status, *args, **kwargs):
        token = ROLE.set("child-"+task_id)
        event("child_created", child_id=task_id, label=label)
        try:
            return await original_child(manager,task_id,task,label,origin,status,*args,**kwargs)
        finally:
            event("child_ended", child_id=task_id, terminal=status.stop_reason)
            ROLE.reset(token)
    SubagentManager._run_subagent = traced_child
    original_run = loop.runner.run
    public = CONFIG["public"]
    history = RegisteredHistory(task,sid,public_paths=public["inputs"]+public["writes"])
    async def run(spec):
        if spec.session_key != sid:
            return await original_run(spec)
        event("parent_start", tools=sorted(spec.tools.tool_names), arm=CONFIG["arm"])
        frontier = wave = None
        if CONFIG["arm"] == "sp":
            version = CONFIG.get("frontier_version", "passive-v1")
            review_readiness = version in READINESS_POLICIES
            forced = version == CODEX_POLICY_VERSION or review_readiness
            controlled = version == CONTROL_VERSION or forced
            if version not in ("passive-v1", VERSION) and not controlled:
                raise ValueError("Unregistered frontier version")
            if forced and (CONFIG["offer_predictor"], CONFIG["offer_response_policy"], CONFIG["max_sp_children"]) != (
                "fixed_positive", "forced_parallel", 2
            ):
                raise ValueError("Unregistered Codex comparison settings")
            async def ask_report(messages, schema):
                token = ROLE.set("frontier-report")
                try:
                    return await provider.chat(messages=messages, tools=[schema], model=CONFIG["model"],
                                               max_tokens=1536, temperature=0)
                finally:
                    ROLE.reset(token)
            async def ask_control(role, messages, schema):
                token = ROLE.set(role)
                try:
                    name = schema["function"]["name"]
                    return await provider.chat(messages=messages, tools=[schema], model=CONFIG["model"],
                        max_tokens=1536, temperature=0,
                        tool_choice={"type":"function", "function":{"name":name}})
                finally:
                    ROLE.reset(token)
            cls, options = ParentFrontier, {}
            if version == VERSION:
                cls = HandshakeFrontier
                options = {"ask_report": ask_report, "component_files": CONFIG["component_files"]}
            if controlled:
                cls = ControlFrontier
                options = {"ask_control": ask_control, "component_profiles": CONFIG["component_profiles"],
                           "forced_parallel": forced, "review_readiness": review_readiness}
            if review_readiness:
                options["public_checks"] = {
                    p["focused_check"]: set(p["read_set"] + p["write_set"])
                    for p in CONFIG["component_profiles"]
                }
            if version in (EVIDENCE_POLICY_VERSION, DELIVERY_POLICY_VERSION):
                options["pinned_readiness_inputs"] = CONFIG["pinned_readiness_inputs"]
            wave = DeliveryWave(workspace=CASE/"parent",state_dir=CASE/"journal",destination="delivery",
                       run_key=sid,input_files=public["inputs"],writable_files=public["writes"],
                       generated_files=public["outputs"],verify=VerificationClient(
                           CASE/"exchange",CONFIG["recipe"],timeout=CONFIG.get("public_verification_timeout_s",180)),
                       verification_id=CONFIG["recipe"],history=history,
                       child_options={"bus":bus,"max_tool_result_chars":32000,"max_iterations":100},
                       parent_join=version == VERSION or controlled,
                       allow_auxiliary_python=CONFIG.get("allow_auxiliary_python", False),
                       protect_generated=CONFIG.get("protect_generated", False),
                       focused_checks=CONFIG.get("focused_checks") if controlled else None)
            predictor = FixedPositivePredictor() if forced else NanobotValuePredictor(
                endpoint=url+"/critic/v1/chat/completions", model=CONFIG["model"],
                portable_openai_compatible=True, include_branch_profiles=True, audit_path=CASE/"critic.jsonl")
            if version == VERSION or controlled:
                options["observe_adoption"] = wave.observe_adoption
            frontier = cls.create(**options,predictor=predictor,mode="active",registry=spec.tools,
                       owner=(sid,CONFIG["task"],"root"),session_key=sid,task=task,workspace=root,
                       contract_paths=CONFIG.get("contract_paths", ["work_units.json"]),
                       history=history,execute_plan=wave.execute)
            wave.parent_frontier = frontier
            spec = replace(spec,hook=CompositeHook([spec.hook,frontier]))
        try:
            receipt = None
            if wave and wave.parent_join:
                result, receipt = await ParentSubmission(wave, event).run(original_run, spec, early_verification=True)
            else:
                result = await original_run(spec)
            event("parent_end", stop=result.stop_reason, error=result.error, tools=result.tools_used)
            (CASE/"parent-trace.json").write_text(json.dumps(result.messages,ensure_ascii=False,default=str))
            if wave and not wave.parent_join:
                if wave.record_path.exists():
                    receipt = await wave.resume()
                elif result.stop_reason == "completed":
                    receipt = await wave.execute()
            if receipt is not None:
                (CASE/"delivery-receipt.json").write_text(json.dumps(receipt,ensure_ascii=False))
                event("delivery", status=receipt["status"], mode=receipt.get("mode"), reason=receipt.get("reason"))
            return result
        finally:
            if frontier:
                frontier.finish()
                (CASE/"frontier.json").write_text(json.dumps({"offers":frontier.bridge.events,"frontier":frontier.log},
                                                            ensure_ascii=False, default=str))
    loop.runner.run = run
    try:
        await loop.process_direct(task, session_key=sid)
        if not (CASE/"parent-trace.json").is_file():
            raise RuntimeError("Missing registered native parent turn")
    finally:
        await loop.aclose()
        server.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
