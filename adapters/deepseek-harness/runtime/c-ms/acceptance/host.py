"""Headless DSH integration acceptance. Invoke via run-host.sh (no external network)."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1]
TEMPLATE = Path("/template")
MODULES = Path("/installed-agent/dsh-cli/node_modules")
CLI = MODULES / "@deepseek-ai/dsh/lib/bin.js"
POLICY = json.loads((SOURCE / "acceptance/profiles.json").read_text())
USER_TEXT = "Read fixture.txt using bash and report its content."
FIXTURE_TEXT = "fixture-payload-c3a95"
CALL = "toolu_headless_read"


def sha(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.paths.append(self.path)
        requests = self.server.bodies
        requests.append(body)
        if not self.path.split("?")[0].endswith("/messages") or len(requests) > 5:
            self.send_error(400, "Unexpected fixture request")
            return
        index = len(requests)
        events = []
        def push(kind, **fields):
            events.append({"type": kind, **fields})

        push("message_start", message={
            "type": "message", "id": "msg_offline_" + str(index), "role": "assistant",
            "model": POLICY["model"], "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": {"input_tokens": 4, "output_tokens": 0},
        })
        is_task = any(t["name"] == "bash" for t in body.get("tools", []))
        has_result = any(b.get("type") == "tool_result" for m in body["messages"]
                         if isinstance(m.get("content"), list) for b in m["content"])
        use_tool = is_task and not has_result
        if use_tool:
            push("content_block_start", index=0, content_block={
                "type": "tool_use", "id": CALL, "name": "bash", "input": {}})
            arguments = {"description": "Read the offline marker", "command": "cat fixture.txt"}
            push("content_block_delta", index=0, delta={
                "type": "input_json_delta", "partial_json": json.dumps(arguments)})
            reason = "tool_use"
        else:
            push("content_block_start", index=0, content_block={"type": "text", "text": ""})
            push("content_block_delta", index=0, delta={"type": "text_delta", "text": FIXTURE_TEXT})
            reason = "end_turn"
        push("content_block_stop", index=0)
        push("message_delta", delta={"stop_reason": reason, "stop_sequence": None},
             usage={"output_tokens": 4})
        push("message_stop")
        if body.get("stream"):
            data = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n"
                           for e in events).encode()
            mime = "text/event-stream"
        else:
            assert not use_tool, "Expected streamed primary request"
            data = json.dumps({**events[0]["message"], "stop_reason": "end_turn",
                               "content": [{"type": "text", "text": "Offline fixture"}]}).encode()
            mime = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def install_profiles(root, modules, template):
    # The mirror belongs to this experiment. The original install is only read.
    mirror = root / "modules"
    mirror.mkdir()
    for entry in modules.iterdir():
        if entry.name != "@local":
            (mirror / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
    local = mirror / "@local"
    local.mkdir()
    (local / "dsh-semserve-shadow").symlink_to(SOURCE / "plugin", target_is_directory=True)
    for name, settings in POLICY["profiles"].items():
        profile = root / name / "profiles/headless"
        profile.mkdir(parents=True)
        for filename in ["agent-team-defaults.json", "cordis.yml"]:
            shutil.copyfile(template / filename, profile / filename)
        if settings["extraBundles"]:
            package = json.loads((template / "package.json").read_text())
            package["dsh"]["profile"]["bundles"].extend(settings["extraBundles"])
            (profile / "package.json").write_text(json.dumps(package))
        else:
            shutil.copyfile(template / "package.json", profile / "package.json")
        profile_modules = mirror if settings["extraBundles"] else modules
        (profile / "node_modules").symlink_to(profile_modules, target_is_directory=True)


def configure(home, mode, journal, template):
    base = (template / "cordis.patch.yml").read_text().split("# Zhipu")[0]
    patch = base + ("\n- id: llm-deepseek\n  config:\n    maxTokens: 32768\n"
                    "    thinking: disabled\n    reasoningEffort: off\n")
    if mode is not None:
        patch += ("\n- id: semserve-shadow\n  config:\n"
                  f"    mode: '{mode}'\n    journalDirectory: '{journal}'\n")
    (home / "profiles/headless/cordis.patch.yml").write_text(patch)


def run_phase(root, server, label, profile, mode):
    home = root / profile
    journal = root / ("journal-" + profile)
    previous = {p: p.read_bytes() for p in journal.glob("*/*.json")}
    configure(home, mode, journal, TEMPLATE)
    server.bodies, server.paths = [], []
    env = {
        "PATH": os.environ["PATH"], "HOME": str(root / "user"), "LANG": "C.UTF-8",
        "DSH_HOME": str(home), "DSH_MODEL": POLICY["model"],
        "DEEPSEEK_API_KEY": "offline-local-fixture",
        "DEEPSEEK_BASE_URL": f"http://127.0.0.1:{server.server_port}/anthropic",
        "NO_COLOR": "1", "DO_NOT_TRACK": "1", "CI": "1",
    }
    args = ["node", str(CLI), "--profile", "headless", "--json", "-"]
    result = subprocess.run(args, env=env, cwd=root / "work", input=USER_TEXT,
                            capture_output=True, text=True, timeout=50)
    requests = [b for b in server.bodies if any(t["name"] == "bash" for t in b.get("tools", []))]
    current = {p: p.read_bytes() for p in sorted(journal.glob("*/*.json"))}
    records = [json.loads(b) for p, b in current.items() if p not in previous]
    variants = [e["type"] for e in records]
    pair = [e for e in records if e["type"] in ("tool/call", "tool/result")]
    journal_ok = (not records if mode != "shadow" else
                  len(pair) == 2 and pair[0]["type"] == "tool/call" and
                  pair[0]["toolName"] == "bash" and pair[1]["type"] == "tool/result" and
                  pair[0]["callKey"] == pair[1]["callKey"] and
                  pair[1]["callSeq"] == pair[0]["seq"] and not pair[1]["isError"] and
                  "step/end" in variants)
    checks = {"cli_exited": result.returncode == 0, "two_task_requests": len(requests) == 2,
              "journal": journal_ok, "journal_no_write_error":
              "SEMSERVE_SHADOW_EVIDENCE_ERROR" not in result.stderr,
              "earlier_journal_intact": all(current.get(p) == b for p, b in previous.items())}
    native = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    native_tool = [e for e in native if e["type"] in ("tool_call", "tool_result")]
    checks["native_bash_pair"] = (len(native_tool) == 2 and native_tool[0].get("tool") == "bash"
                                  and native_tool[0].get("callId") == native_tool[1].get("callId") == CALL
                                  and native_tool[1].get("status") == "completed"
                                  and FIXTURE_TEXT in str(native_tool[1].get("result")))
    checks["native_fixture_final"] = any(e["type"] == "final" and e.get("text") == FIXTURE_TEXT
                                         for e in native)
    result_data = {"profile": profile, "mode": mode, "checks": checks, "paths": server.paths,
                   "journal_types": variants, "exit_code": result.returncode,
                   "old_journal_files": len(previous), "new_journal_files": len(records),
                   "request_shapes": [{"model": b.get("model"), "stream": b.get("stream"),
                                       "tools": len(b.get("tools", [])),
                                       "system_sha256": sha(b.get("system")),
                                       "tool_schema_sha256": sha(b.get("tools", [])),
                                       "messages_sha256": sha(b["messages"]),
                                       "roles": [m["role"] for m in b["messages"]]} for b in server.bodies]}
    if requests:
        first = requests[0]
        tools = first.get("tools", [])
        result_data.update(tool_names=[x["name"] for x in tools], tool_schema_sha256=sha(tools),
                           system_sha256=sha(first.get("system")), user_messages_sha256=sha(first["messages"]),
                           model=first.get("model"), thinking=first.get("thinking"),
                           max_tokens=first.get("max_tokens"))
        checks["model_and_tools"] = (first.get("model") == POLICY["model"] and
                                     first.get("thinking", {}).get("type") == "disabled" and
                                     first.get("max_tokens") == 32768 and
                                     "bash" in result_data["tool_names"] and
                                     "spawn_teammate" in result_data["tool_names"])
        checks["user_prompt_on_wire"] = USER_TEXT in json.dumps(first["messages"])
    if len(requests) >= 2:
        blocks = [b for m in requests[1]["messages"] if m["role"] == "user"
                  and isinstance(m["content"], list) for b in m["content"]]
        checks["successful_native_tool_result_back_on_wire"] = any(
            b.get("type") == "tool_result" and b.get("tool_use_id") == CALL
            and not b.get("is_error") and FIXTURE_TEXT in json.dumps(b.get("content")) for b in blocks)
    if not all(checks.values()):
        result_data["stderr_tail"] = result.stderr[-1700:]
        result_data["stdout_tail"] = result.stdout[-1000:]
    return result_data


def validate_inputs(modules, template):
    frozen = json.loads((SOURCE / "freeze.json").read_text())
    names = {"agent-team-defaults.json", "cordis.yml", "cordis.patch.yml", "package.json"}
    if set(frozen["profileFileSha256"]) != names:
        raise ValueError("Incomplete frozen headless template")
    input_hashes = {
        name: hashlib.sha256((template / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        for name in sorted(names)}
    if input_hashes != frozen["profileFileSha256"]:
        raise ValueError("Headless template differs from freeze.json")
    versions = {name: json.loads((modules / name / "package.json").read_text())["version"]
                for name in ("@deepseek-ai/dsh", "@deepseek-ai/dsh-experimental-agent-team-profile")}
    if set(versions.values()) != {POLICY["version"]} or not (modules / "@deepseek-ai/dsh/lib/bin.js").is_file():
        raise ValueError("Pinned DSH CLI/Agent Team packages are missing or differ in version")
    return versions, input_hashes


def prepare_pair(root, modules, template, mode):
    versions, hashes = validate_inputs(modules, template)
    root.mkdir(mode=0o700, exist_ok=False)
    install_profiles(root, modules, template)
    configure(root / "baseline", None, root / "journal-baseline", template)
    configure(root / "experimental", mode, root / "journal-experimental", template)
    return {"versions": versions, "profile_input_sha256": hashes,
            "dsh_homes": {name: str(root / name) for name in POLICY["profiles"]},
            "mode": mode}


def main():
    p = argparse.ArgumentParser()
    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument("--image-id", help="Run the isolated Docker host fixture")
    action.add_argument("--prepare-only", type=Path, metavar="NEW_DIRECTORY",
                        help="Create two new local DSH homes without launching either one")
    p.add_argument("--node-modules", type=Path, default=MODULES)
    p.add_argument("--profile-template", type=Path, default=TEMPLATE)
    p.add_argument("--mode", choices=("off", "shadow"), default="shadow")
    args = p.parse_args()
    if args.prepare_only is not None:
        root = args.prepare_only.absolute()
        try:
            result = prepare_pair(root, args.node_modules.resolve(strict=True),
                                  args.profile_template.resolve(strict=True), args.mode)
        except FileExistsError:
            p.error(f"Target already exists; choose a new directory: {root}")
        print(json.dumps(result, indent=2))
        return
    frozen = json.loads((SOURCE / "freeze.json").read_text())
    if args.image_id != frozen["imageId"]:
        raise ValueError("Image ID differs from freeze.json")
    if args.node_modules != MODULES or args.profile_template != TEMPLATE or args.mode != "shadow":
        p.error("The host acceptance fixture uses the frozen container paths and mode sequence")
    interfaces = sorted(p.name for p in Path("/sys/class/net").iterdir())
    assert interfaces == ["lo"], interfaces
    proof = {"image_id": args.image_id, "network_interfaces": interfaces,
             "external_provider_requests": 0, "phases": {}}
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="sp-") as tmp:
        root = Path(tmp) / "pair"
        cmd = [sys.executable, "-B", __file__, "--prepare-only", str(root),
               "--node-modules", str(MODULES), "--profile-template", str(TEMPLATE)]
        prepared = json.loads(subprocess.run(cmd, check=True, capture_output=True, text=True).stdout)
        proof.update(versions=prepared["versions"], profile_input_sha256=prepared["profile_input_sha256"])
        base = root / "baseline/profiles/headless"
        proof["baseline_direct_sources"] = {
            name: (base / name).read_bytes() == (TEMPLATE / name).read_bytes()
            for name in ("agent-team-defaults.json", "cordis.yml", "package.json")}
        proof["baseline_direct_sources"]["original_node_modules"] = (base / "node_modules").resolve() == MODULES
        if not all(proof["baseline_direct_sources"].values()):
            raise RuntimeError("Baseline profile does not preserve the frozen native package/configuration")
        collision = subprocess.run([*cmd, "--mode", "off"], capture_output=True, text=True)
        proof["prepare_existing_target_rejected"] = collision.returncode == 2 and "Target already exists" in collision.stderr
        if not proof["prepare_existing_target_rejected"]:
            raise RuntimeError("Profile generator overwrote an existing target")
        (root / "user").mkdir()
        (root / "work").mkdir()
        (root / "work/fixture.txt").write_text(FIXTURE_TEXT)
        with ThreadingHTTPServer(("127.0.0.1", 0), Gateway) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for label, profile, mode in POLICY["sequence"]:
                    proof["phases"][label] = run_phase(root, server, label, profile, mode)
            finally:
                server.shutdown()
                thread.join()
        fields = ("tool_schema_sha256", "system_sha256", "user_messages_sha256")
        proof["identical_across_four"] = {
            key: all(key in v for v in proof["phases"].values())
            and len({v[key] for v in proof["phases"].values()}) == 1
            for key in fields}
        # Host helper requests may interleave with model steps. Compare by role/tool
        # signature without changing prompt contents, model names or tool ordering.
        views = []
        for data in proof["phases"].values():
            rows = sorted((r["tools"], tuple(r["roles"]), r["system_sha256"], r["tool_schema_sha256"])
                          for r in data["request_shapes"])
            views.append(rows)
        proof["identical_across_four"]["all_wire_systems_and_menus"] = all(v == views[0] for v in views)
    proof["passed"] = all(all(v["checks"].values()) for v in proof["phases"].values()) and all(
        proof["identical_across_four"].values())
    print(json.dumps(proof, indent=2, ensure_ascii=False))
    raise SystemExit(0 if proof["passed"] else 1)


if __name__ == "__main__":
    main()
