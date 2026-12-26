"""Host-owned recipes in fresh, networkless containers. The agent never receives a Docker socket."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

from delivery_files import auxiliary_python, decode, encode, hashes, put, snapshot


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save(path, value):
    temp = path.with_suffix(".partial")
    temp.write_text(json.dumps(value))
    os.replace(temp, path)


class VerificationUnavailable(RuntimeError):
    """A worker failure. Deposited files can be rechecked offline."""


class PublicVerifier:
    """Configure on the trusted host. Recipes contain fixed argv, source allowlist and output names."""

    def __init__(self, image, recipes, timeout=60):
        if not image.startswith("sha256:") or len(image) != 71:
            raise ValueError("Pin the local image ID")
        self.image, self.recipes, self.timeout = image, recipes, timeout
        self.registration = fingerprint([image, recipes, timeout])

    def step(self, folder, argv, *, readonly=False):
        name = "sp-n3-check-" + uuid.uuid4().hex
        cmd = [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--pull=never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--pids-limit",
            "64",
            "--memory",
            "512m",
            "--cpus",
            "1",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev",
            "--mount",
            f"type=bind,source={folder},target=/work" + (",readonly" if readonly else ""),
            "--workdir",
            "/work",
            "--env",
            "HOME=/tmp",
            "--entrypoint",
            argv[0],
            self.image,
            *argv[1:],
        ]
        started = time.monotonic()
        # Spool output; a chatty test must not consume the host's RAM or the next model input.
        with tempfile.TemporaryFile() as log:
            try:
                code = subprocess.run(
                    cmd, stdout=log, stderr=subprocess.STDOUT, timeout=self.timeout
                ).returncode
                status = "passed" if code == 0 else "failed"
            except subprocess.TimeoutExpired:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=20)
                status, code = "timeout", None
            log.seek(0)
            sha = hashlib.sha256()
            for block in iter(lambda: log.read(65536), b""):
                sha.update(block)
            log.seek(0)
            return {
                "argv": argv,
                "status": status,
                "exit_code": code,
                "elapsed_s": round(time.monotonic() - started, 3),
                "output_sha256": sha.hexdigest(),
                "output_excerpt": log.read(1200).decode(errors="replace"),
            }

    def check(self, label, files):
        recipe = self.recipes[label]
        extras = files.keys() - set(recipe["sources"])
        if extras and (not recipe.get("allow_auxiliary_python") or not all(map(auxiliary_python, extras))):
            raise ValueError("unexpected sources for registered recipe")
        if files.keys() & set(recipe["generated"]):
            raise ValueError("stale generated input")
        stages = recipe["stages"]
        if not stages or stages[-1][0] not in ("check", "build_and_check", "public_boundary"):
            raise ValueError("a terminal public check is required")
        receipt = {
            "registration": self.registration,
            "recipe": label,
            "inputs_sha256": hashes(files),
            "steps": [],
            "passed": False,
            "generated_sha256": {},
        }
        if any(
            receipt["inputs_sha256"].get(p) != sha for p, sha in recipe.get("pinned_sources", {}).items()
        ):
            receipt["reason"] = "frozen_public_check_input_changed"
            return {"receipt": receipt, "generated": {}}
        missing_sources = sorted(set(recipe["required"]) - files.keys())
        if missing_sources:
            receipt.update(reason="missing_registered_sources", missing_sources=missing_sources)
            return {"receipt": receipt, "generated": {}}
        generated = {}
        for stage, argv in stages:
            is_check = stage in ("check", "public_boundary")
            if stage == "build_and_check" and (len(stages) != 1 or generated):
                raise ValueError("Combined build and check must execute once on a clean workspace")
            with tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                put(work, {**files, **generated})
                if is_check:
                    if set(generated) != set(recipe["generated"]):
                        receipt["reason"] = "build_missing_outputs"
                        return {"receipt": receipt, "generated": {}}
                # The registered component build is the only stage allowed to publish its outputs.
                if is_check and recipe.get("readonly_checks"):
                    step = self.step(work, argv, readonly=True)
                    step["workspace_readonly"] = True
                else:
                    step = self.step(work, argv)
                receipt["steps"].append({"stage": stage, **step})
                if step["exit_code"] == 125:
                    raise VerificationUnavailable(
                        "Docker check could not start: " + step["output_excerpt"]
                    )
                forbidden = recipe.get("forbidden_check_outputs", []) if is_check else []
                created = sorted(p for p in forbidden if os.path.lexists(work / p))
                if created:
                    receipt.update(reason="component_check_wrote_generated_outputs", changed_outputs=created)
                    return {"receipt": receipt, "generated": {}}
                if step["status"] != "passed":
                    receipt["reason"] = stage + "_" + step["status"]
                    receipt["missing_outputs"] = sorted(set(recipe["generated"]) - snapshot(work, recipe["generated"]).keys())
                    return {"receipt": receipt, "generated": {}}
                if snapshot(work, files) != files:
                    receipt["reason"] = "verification_modified_sources"
                    return {"receipt": receipt, "generated": {}}
                produced = snapshot(work, recipe["generated"])
                if stage == "build_and_check" and set(produced) != set(recipe["generated"]):
                    receipt["reason"] = "verified_build_missing_outputs"
                    receipt["missing_outputs"] = sorted(set(recipe["generated"]) - produced.keys())
                    return {"receipt": receipt, "generated": {}}
                if is_check and produced != generated:
                    receipt.update(reason="check_modified_generated_artifact",
                                   changed_outputs=sorted(p for p in generated.keys() | produced.keys()
                                                          if generated.get(p) != produced.get(p)))
                    return {"receipt": receipt, "generated": {}}
                generated = produced
        receipt.update(passed=True, generated_sha256=hashes(generated))
        return {"receipt": receipt, "generated": encode(generated)}


class VerificationClient:
    """A private per-run exchange with the host verifier. Only registered recipes are accepted."""

    def __init__(self, folder, registration, timeout=180):
        self.folder, self.registration, self.timeout = folder, registration, timeout

    async def __call__(self, label, files):
        job = self.folder / uuid.uuid4().hex
        job.mkdir()
        save(
            job / "request.json",
            {"registration": self.registration, "recipe": label, "files": encode(files)},
        )
        try:
            async with asyncio.timeout(self.timeout):
                while not (job / "reply.json").exists():
                    await asyncio.sleep(0.1)
        except TimeoutError as exc:
            raise VerificationUnavailable("verification worker timed out") from exc
        result = json.loads((job / "reply.json").read_text())
        if "error" in result:
            if result.get("retryable"):
                raise VerificationUnavailable(result["error"])
            raise ValueError("verification unavailable: " + result["error"])
        receipt = result["receipt"]
        if (
            receipt["registration"] != self.registration
            or receipt["recipe"] != label
            or receipt["inputs_sha256"] != hashes(files)
        ):
            raise ValueError("verification receipt did not match registered inputs")
        return result

    @staticmethod
    def service(job, verifier):
        try:
            request = json.loads((job / "request.json").read_text())
            if request["registration"] != verifier.registration:
                raise ValueError("wrong verification recipe")
            result = verifier.check(request["recipe"], decode(request["files"]))
        except Exception as exc:
            result = {
                "error": f"{type(exc).__name__}: {exc}",
                "retryable": isinstance(exc, (OSError, VerificationUnavailable)),
            }
        save(job / "reply.json", result)
