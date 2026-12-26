"""Run a separately registered task with the frozen Nanobot SP solver."""

import argparse
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid


ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / "host"), str(ROOT / "runtime")]

from chat_meter import ChatMeter
from delivery_files import path_name
from pilot_gateway import LocalHandler, LocalServer, atomic, key
from public_verification import PublicVerifier, VerificationClient


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def bind(command, source, target, *, readonly=False):
    if "," in str(source) or "," in target:
        raise ValueError("Docker bind paths must not contain commas")
    command.extend(["--mount", f"type=bind,source={source},target={target}" + (",readonly" if readonly else "")])


def solve(job, workspace, profile, output, *, offline=False):
    if any(p.is_symlink() for p in workspace.rglob("*")) or output == workspace or workspace in output.parents:
        raise ValueError("Use a standalone workspace without symlinks and an output directory outside it")
    image = job["solver_image"]
    if not image.startswith("sha256:") or len(image) != 71:
        raise ValueError("Pin the local solver image ID")
    timeout = int(job.get("timeout_seconds", 3600))
    if timeout <= 0:
        raise ValueError("A positive solver timeout is required")
    verification = job["verification"]
    verifier = PublicVerifier(verification["image"], verification["recipes"], verification.get("timeout_seconds", 120))
    config = dict(job["cell"], model=profile["model"], recipe=verifier.registration)
    config["attempt"] = "nanobot-sp-" + uuid.uuid4().hex
    for items in config["public"].values():
        for name in items:
            path_name(name)
    pins = config.get("pinned_readiness_inputs", {})
    initial = [name for name in config["public"]["inputs"] if (workspace / name).is_file()]
    for name in initial:
        if hashlib.sha256((workspace / name).read_bytes()).hexdigest() != pins.get(name):
            raise ValueError(f"Frozen public input differs from its trusted registration: {name}")
    config["public_input_guard"] = {"bind_read_only": initial}

    output.mkdir(parents=True)
    case = output / "case"
    parent = case / "parent"
    shutil.copytree(workspace, parent)
    exchange = case / "exchange"
    exchange.mkdir()
    meter_dir = output / "meter"
    meter_dir.mkdir()
    config_file = output / "config.json"
    atomic(config_file, config)
    meter = ChatMeter(output, None if offline else key(), profile, offline=offline,
                      max_usd=Decimal(str(profile["max_usd_per_task"])),
                      http_slots=profile.get("http_slots", 4), isolate_child_failures=config["arm"] == "sp")

    command = ["docker", "run", "--rm", "--name", config["attempt"], "--pull=never", "--network=none",
               "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
               "--user", f"{os.getuid()}:{os.getgid()}", "--pids-limit=192", "--cpus=2", "--memory=3g",
               "--tmpfs", "/tmp:rw,exec,nosuid,nodev", "-e", "HOME=/tmp", "-e", "PYTHONPATH=/bridge:/sp",
               "-e", "PYTHONDONTWRITEBYTECODE=1", "-w", "/app"]
    for src,dest,ro in ((case,"/case",False),(parent,"/app",False),(meter_dir,"/meter",True),
                        (ROOT/"runtime","/bridge",True),(ROOT/"sp","/sp",True),(config_file,"/config.json",True)):
        bind(command, src, dest, readonly=ro)
    for path in initial:
        for alias in ("/app","/case/parent"):
            bind(command, parent/path, f"{alias}/{path}", readonly=True)
    command.extend(["--entrypoint", job.get("solver_python", "/usr/local/bin/python"),
                    image, "-B", "/bridge/pilot_inside.py"])

    with LocalServer(str(meter_dir / "socket"), LocalHandler) as server:
        server.meter = meter
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            started = time.monotonic()
            with (output / "solver.log").open("wb") as log, subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT) as proc:
                try:
                    while proc.poll() is None:
                        if time.monotonic() - started >= timeout:
                            raise TimeoutError("The solver exceeded its registered limit")
                        for request in exchange.glob("*/request.json"):
                            if not (request.parent / "reply.json").exists():
                                VerificationClient.service(request.parent, verifier)
                        time.sleep(0.15)
                finally:
                    if proc.poll() is None:
                        subprocess.run(["docker", "stop", "-t", "3", config["attempt"]],
                                       capture_output=True, timeout=20)
                if proc.returncode:
                    raise RuntimeError(f"Solver exited {proc.returncode}; inspect {output / 'solver.log'}")
        finally:
            server.shutdown()
            worker.join()
    print(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job", type=Path, required=True, help="Trusted solver and public verification registration")
    parser.add_argument("--workspace", type=Path, required=True, help="Public input directory")
    parser.add_argument("--provider", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="New output directory")
    parser.add_argument("--offline", action="store_true", help="Use the fixed local response fixture")
    args = parser.parse_args()
    solve(read(args.job), args.workspace.resolve(strict=True), read(args.provider), args.output.resolve(), offline=args.offline)


if __name__ == "__main__":
    main()
