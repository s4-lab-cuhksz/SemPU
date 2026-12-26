"""One durable, parent-authorized SP coding wave or a serial whole-task delivery."""

import asyncio
from contextlib import contextmanager
import ctypes
from dataclasses import asdict, replace
import fcntl
import json
import os
from pathlib import Path
import tempfile

from nanobot.agent.hook import AgentHook, CompositeHook
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.context import current_request_context
from nanobot.agent.tools.shell import ExecTool

from coding_child import CodingChild
from delivery_files import auxiliary_python, decode, hashes, names, path_name, put, snapshot, whole_tree
from live_frontier import digest
from public_verification import VerificationUnavailable


ADOPTED_LINEAGE = frozenset({"identical_at_submission", "observed_adopted_then_edited"})


class Rejected(ValueError):
    """The wave has no publishable delivery; retain its inputs, evidence and children."""


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def flush_tree(root):
    for directory, _, files in os.walk(root, topdown=False):
        for name in files:
            with open(Path(directory) / name, "rb") as handle:
                os.fsync(handle.fileno())
        sync_dir(directory)
    sync_dir(root.parent)


def write_record(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
        json.dump(value, f, ensure_ascii=False, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    sync_dir(path.parent)


def publish_directory(src, dst):
    # An unrelated, even empty, destination must never be replaced.
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(-100, os.fsencode(src), -100, os.fsencode(dst), 1):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(dst))
    sync_dir(dst.parent)
    sync_dir(src.parent)


class DeliveryWave:
    def __init__(
        self,
        *,
        workspace,
        state_dir,
        destination,
        run_key,
        input_files,
        writable_files,
        generated_files,
        verify,
        verification_id,
        history,
        child_options,
        focused_checks=None,
        parent_join=False,
        allow_auxiliary_python=False,
        protect_generated=False,
    ):
        self.root = Path(workspace).resolve(strict=True)
        self.state = Path(state_dir).resolve()
        if (
            self.state == self.root
            or self.state.is_relative_to(self.root)
            or self.root.is_relative_to(self.state)
        ):
            raise ValueError("Use a private per-run journal directory outside the public workspace")
        self.state.mkdir(parents=True, exist_ok=True)
        self.dst = self.root / path_name(destination)
        if self.dst.parent != self.root or self.state.stat().st_dev != self.root.stat().st_dev:
            raise ValueError("Delivery must be a top-level directory on the journal filesystem")
        self.inputs = names(input_files)
        self.writable = set(names(writable_files))
        self.sources = names(set(self.inputs) | self.writable)
        self.generated = names(generated_files)
        names([*self.sources, *self.generated])
        if set(self.generated).intersection(self.sources) or any(
            p.split("/")[0] == destination for p in [*self.sources, *self.generated]
        ):
            raise ValueError("Generated files and delivery directory must be separate from sources")
        self.focused = dict(focused_checks or {})
        self.parent_join = parent_join
        self.allow_auxiliary_python = allow_auxiliary_python
        self.protect_generated = protect_generated
        self.registration = digest(
            [
                run_key,
                str(self.root),
                destination,
                self.inputs,
                sorted(self.writable),
                self.generated,
                verification_id,
                self.focused,
            ] + (["parent-integrates-v2"] if parent_join else [])
            + (["parent-auxiliary-python"] if allow_auxiliary_python else [])
        )
        self.verify, self.history, self.options = verify, history, child_options
        self.parent_frontier = None
        self.record_path = self.state / "checkpoint.json"
        self.tracking_returns = False

    @contextmanager
    def lock(self, name="wave.lock"):
        with (self.state / name).open("a+b") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Rejected("wave_in_progress") from None
            yield

    def load(self):
        row = json.loads(self.record_path.read_text())
        if row["registration"] != self.registration:
            raise Rejected("registration_mismatch")
        return row

    def save(self, row, status=None):
        if status:
            row["status"] = status
        write_record(self.record_path, row)

    def parent_snapshot(self):
        paths = self.sources
        if self.allow_auxiliary_python:
            extras = (p.relative_to(self.root).as_posix() for p in self.root.rglob("*.py"))
            paths = names([*paths, *(p for p in extras if auxiliary_python(p))])
        return snapshot(self.root, paths)

    def claims(self, plan):
        policy = plan.acceptance_policy
        if (
            plan.join_policy != "all_terminal"
            or plan.failure_policy != "continue"
            or plan.deadline_seconds is not None
            or policy.validators
            or policy.operator != "all"
            or policy.minimum_score != 0
        ):
            raise Rejected("unsupported_parallel_plan_policy")
        claims = []
        seen = set()
        for s in plan.subtasks:
            c = s.inputs.get("_runtime_implementation_contract")
            if not c or s.depends_on or s.input_refs:
                raise Rejected("independent_implementation_contract_required")
            targets = set(s.required_test_targets) | set(
                c["completion_contract"].get("required_test_targets", [])
            )
            if targets - {self.focused.get(c["candidate_id"])} or set(s.required_artifact_kinds) - {
                "file"
            }:
                raise Rejected("unregistered_branch_completion_requirement")
            owned = names(c["owned_outputs"])
            required = names(
                set(c["completion_contract"]["required_artifact_paths"]) | set(s.required_artifact_paths)
            )
            reads = names(c["read_set"])
            if (
                not required
                or not set(required) <= set(owned)
                or not set(owned) <= self.writable
                or not set(reads) <= set(self.sources)
            ):
                raise Rejected("out_of_scope_contract")
            if seen.intersection(owned):
                raise Rejected("write_conflict")
            if any(
                set(x["reads"]).intersection(owned) or set(reads).intersection(x["owned"])
                for x in claims
            ):
                raise Rejected("read_write_dependency")
            seen.update(owned)
            claims.append(
                {
                    "branch_id": s.id,
                    "candidate": c["candidate_id"],
                    "task": s.task,
                    "reads": reads,
                    "owned": owned,
                    "required": required,
                    "focused_check": c["focused_check"],
                }
            )
            if self.protect_generated:
                claims[-1]["implementation_rule"] = (
                    "compute(payload) must return its value without writing, replacing or deleting files. "
                    "The frozen component runner alone writes the generated result files."
                )
        if (
            len(claims) != 2
            or len({x["branch_id"] for x in claims}) != 2
            or len({x["candidate"] for x in claims}) != 2
        ):
            raise Rejected("expected_two_distinct_branches")
        return claims

    def summary(self, row):
        return {
            k: row[k]
            for k in ("status", "mode", "reason", "fallback_from", "parent_handoff", "branch_lineage",
                      "branches", "whole_check", "delivery", "files")
            if k in row
        }

    async def run_parent(self, parent, spec):
        """Normal entry. A serial decision and an accepted wave use the same whole-task verifier."""
        marker = self.state / "parent.json"
        with self.lock("parent.lock"):
            if self.record_path.exists():
                return None, await self.resume()
            if marker.exists():
                info = json.loads(marker.read_text())
                if info["registration"] != self.registration:
                    raise Rejected("registration_mismatch")
                return None, {
                    "status": "rejected",
                    "reason": info.get("reason", "interrupted_parent_no_delivery"),
                }
            write_record(marker, {"registration": self.registration, "status": "started"})
            self.parent_frontier = parent
            try:
                result = await parent.run(spec)
            finally:
                self.parent_frontier = None
            if self.record_path.exists():
                checkpoint = self.load()
                receipt = (
                    self.summary(checkpoint)
                    if checkpoint["status"] == "verification_pending"
                    else (await self.finish_parent() if self.parent_join and result.stop_reason == "completed"
                          else await self.resume())
                )
            elif result.stop_reason == "completed" and not any(
                e.get("event") == "parent_accepted" for e in parent.bridge.events
            ):
                receipt = await self.execute()
            else:
                receipt = {"status": "rejected", "reason": "parent_ended_without_verifiable_delivery"}
            write_record(
                marker,
                {
                    "registration": self.registration,
                    "native_stop": result.stop_reason,
                    "status": receipt["status"],
                    "reason": receipt.get("reason"),
                },
            )
            return result, receipt

    async def execute(self, plan=None):
        """Call as ParentFrontier.execute_plan; pass no plan only for the registered serial path."""
        key = digest(asdict(plan)) if plan is not None else "serial"
        with self.lock():
            if self.record_path.exists():
                row = self.load()
                if key != row["plan"]:
                    raise Rejected("already_consumed_different_plan")
                return await self.restore(row)
            row = {
                "registration": self.registration,
                "plan": key,
                "mode": "parallel" if plan else "serial",
                "branches": [],
            }
            self.save(row, "preparing")
            try:
                if os.path.lexists(self.dst):
                    raise Rejected("destination_exists")
                claims = self.claims(plan) if plan is not None else []
                base = self.parent_snapshot()
                if plan is not None and self.parent_frontier is not None:
                    frontier = self.parent_frontier
                    versions = {
                        p: r["sha256"] for p, r in frontier.reads.items()
                    } | frontier.bound_versions
                    actual = hashes(base)
                    if any(actual.get(p) != v for p, v in versions.items() if p in self.sources):
                        raise Rejected("accepted_evidence_replaced_before_dispatch")
                if not set(self.inputs) <= base.keys():
                    raise Rejected("missing_registered_input")
                for claim in claims:
                    if not set(claim["reads"]) <= base.keys():
                        raise Rejected("missing_branch_input")
                self.base_dir.mkdir()
                put(self.base_dir, base)
                flush_tree(self.base_dir)
                row["base"] = hashes(base)
                row["branches"] = [{"claim": c, "status": "pending"} for c in claims]
                self.save(row, "dispatching")
                # Every branch claims its durable identity before issuing its native spawn.
                async with asyncio.TaskGroup() as group:
                    for i in range(len(claims)):
                        group.create_task(self.branch(row, i, base))
                return await self.join(row)
            except (Rejected, OSError, ValueError) as exc:
                return self.fail(row, exc)

    @property
    def base_dir(self):
        return self.state / "base"

    def fail(self, row, exc):
        row["reason"] = str(exc)
        self.save(row, "rejected")
        return self.summary(row)

    async def branch(self, row, index, base):
        b = row["branches"][index]
        c = b["claim"]
        folder = self.state / f"branch-{index}"
        try:
            folder.mkdir()
            visible = {p: base[p] for p in set(c["owned"] + c["reads"]) if p in base}
            put(folder, visible)
            b["status"] = "started"
            self.save(row)

            def started(child_id):
                b["child_id"] = child_id
                self.save(row)

            child = CodingChild(root=folder, claim=c, on_start=started, **self.options)
            native = await child.deliver(self.history)
            b["native"] = native
            if not native["ok"]:
                raise Rejected("child_terminal_failure")
            actual = whole_tree(folder)
            changed = {p for p in visible.keys() | actual.keys() if visible.get(p) != actual.get(p)}
            if not changed <= set(c["owned"]) or not changed <= set(native["writes"]):
                raise Rejected("undeclared_change")
            if not set(c["required"]) <= actual.keys() or not set(c["required"]) <= set(
                native["writes"]
            ):
                raise Rejected("missing_materialized_artifact")
            if not visible.keys() <= actual.keys():
                raise Rejected("deletion_not_registered")
            b["materialized"] = hashes({p: actual[p] for p in native["writes"]})
            flush_tree(folder)
            b["branch_tree"] = hashes(actual)
            await self.local_check(b, actual)
        except VerificationUnavailable as exc:
            b.update(status="waiting_local_verifier", reason=str(exc))
        except Exception as exc:
            b.update(status="failed", reason=str(exc), error_type=type(exc).__name__)
        self.save(row)

    async def local_check(self, b, actual):
        recipe = self.focused.get(b["claim"]["candidate"])
        if recipe:
            check = await self.verify(recipe, actual)
            b["local_check"] = check["receipt"]
            if not check["receipt"]["passed"]:
                reason = ("component_compute_wrote_generated_outputs"
                          if check["receipt"].get("reason") == "component_check_wrote_generated_outputs"
                          else "focused_check_failed")
                b.update(status="failed", reason=reason)
                return
        b.pop("reason", None)
        b["status"] = "delivered"

    async def resume(self):
        """Offline-only recovery of deposited files. This entry never starts a child."""
        with self.lock():
            return await self.restore(self.load())

    async def restore(self, row):
        status = row["status"]
        try:
            if status == "rejected":
                return self.summary(row)
            if status in ("published", "publishing"):
                return self.finish_publication(row)
            if status in ("handoff_staging", "awaiting_parent"):
                return self.handoff(row)
            if "final_parent" in row:
                return await self.verify_parent(row)
            if any(b["status"] == "started" for b in row["branches"]):
                raise Rejected("interrupted_branch_state_unknown")
            if status == "preparing" or any(b["status"] == "pending" for b in row["branches"]):
                raise Rejected("interrupted_before_all_branches_dispatched")
            for index, b in enumerate(row["branches"]):
                if b["status"] == "waiting_local_verifier":
                    actual = whole_tree(self.state / f"branch-{index}")
                    if hashes(actual) != b["branch_tree"]:
                        raise Rejected("branch_digest_changed")
                    try:
                        await self.local_check(b, actual)
                    except VerificationUnavailable as exc:
                        b["reason"] = str(exc)
                    self.save(row)
            return await self.join(row)
        except (Rejected, OSError, ValueError) as exc:
            return self.fail(row, exc)

    async def join(self, row):
        if any(b["status"] == "waiting_local_verifier" for b in row["branches"]):
            self.save(row, "verification_pending")
            return self.summary(row)
        selected = list(enumerate(row["branches"]))
        failed = [b for _, b in selected if b["status"] != "delivered"]
        if failed:
            if not self.parent_join or any(b["status"] != "failed" for b in failed):
                raise Rejected("branch_delivery_failed")
            selected = [(index, b) for index, b in selected if b["status"] == "delivered"
                        and self.focused.get(b["claim"]["candidate"])
                        and b.get("local_check", {}).get("passed") is True
                        and b["local_check"].get("recipe") == self.focused[b["claim"]["candidate"]]
                        and b["local_check"].get("inputs_sha256") == b["branch_tree"]]
            if not selected:
                raise Rejected("branch_delivery_failed")
            row["fallback_from"] = "branch_delivery_failed"
        merged = whole_tree(self.base_dir)
        if hashes(merged) != row["base"]:
            raise Rejected("frozen_base_changed")
        if hashes(self.parent_snapshot()) != row["base"]:
            raise Rejected("parent_workspace_changed")
        for index, b in selected:
            branch_dir = self.state / f"branch-{index}"
            if failed and hashes(whole_tree(branch_dir)) != b["branch_tree"]:
                raise Rejected("branch_digest_changed")
            delta = snapshot(branch_dir, b["materialized"])
            if hashes(delta) != b["materialized"]:
                raise Rejected("branch_digest_changed")
            merged.update(delta)
        if self.parent_join and row["mode"] == "parallel":
            # Return exact branch changes without writing over the parent's live sources.
            returned = {p: merged[p] for _, b in selected for p in b["materialized"]}
            staged = Path(tempfile.mkdtemp(prefix="returned-", dir=self.state))
            put(staged, returned)
            flush_tree(staged)
            folder = ".sp-returns-" + row["plan"][:16]
            row.update(return_staging=staged.name, return_inode=staged.stat().st_ino,
                       parent_handoff={"directory": folder, "files": hashes(returned),
                         "instruction": "To retain a returned file, copy it unchanged to the same relative path, "
                         "in a separate tool round before editing it. A file rewritten without observed adoption is "
                         "parent-owned and uses serial fallback. Finish the integration and run whole public checks. "
                         "Local branch checks only cover their registered examples."})
            if failed:
                row["parent_handoff"]["failed_components"] = [
                    {"candidate": b["claim"]["candidate"], "reason": b["reason"],
                     "required_files": b["claim"]["required"],
                     **({"changed_outputs": b["local_check"]["changed_outputs"]}
                        if b.get("local_check", {}).get("changed_outputs") else {})} for b in failed]
                row["parent_handoff"]["instruction"] += " Implement the failed components in the parent workspace."
            self.save(row, "handoff_staging")
            return self.handoff(row)
        return await self.verify_and_publish(row, merged)

    def handoff(self, row):
        info = row["parent_handoff"]
        dst = self.root / info["directory"]
        if not os.path.lexists(dst):
            if row["status"] != "handoff_staging":
                raise Rejected("parent_handoff_missing")
            staged = self.state / row["return_staging"]
            if staged.stat().st_ino != row["return_inode"] or hashes(whole_tree(staged)) != info["files"]:
                raise Rejected("handoff_staging_changed")
            publish_directory(staged, dst)
        if (dst.is_symlink() or not dst.is_dir() or dst.stat().st_ino != row["return_inode"]
                or hashes(whole_tree(dst)) != info["files"]):
            raise Rejected("parent_handoff_changed")
        self.save(row, "awaiting_parent")
        self.tracking_returns = True
        return self.summary(row)

    def observe_adoption(self):
        if not self.tracking_returns:
            return
        with self.lock():
            row = self.load()
            if row["status"] != "awaiting_parent":
                self.tracking_returns = False
                return
            returned = row["parent_handoff"]["files"]
            prior = row.get("adopted", {})
            actual = hashes(snapshot(self.root, returned))
            observed = {p: h for p, h in returned.items() if actual.get(p) == h}
            if observed.keys() - prior.keys():
                row["adopted"] = {**prior, **observed}
                self.save(row)

    async def finish_parent(self):
        """Called after native parent completion. Resume alone never declares completion."""
        with self.lock():
            row = self.load()
            try:
                receipt = await self.restore(row)
                if receipt["status"] != "awaiting_parent":
                    return receipt
                row["final_parent"] = hashes(self.parent_snapshot())
                self.save(row, "parent_finalizing")
                return await self.verify_parent(row)
            except (Rejected, OSError, ValueError) as exc:
                return self.fail(row, exc)

    async def verify_parent(self, row):
        merged = self.parent_snapshot()
        actual = hashes(merged)
        if actual != row["final_parent"]:
            raise Rejected("parent_final_snapshot_changed")
        if row["mode"] == "parallel":
            row = self.classify_parent_delivery(row, actual)
            if row.get("fallback_from"):
                write_record(self.state / "rejected-parallel.json", self.load())
        return await self.verify_and_publish(row, merged)

    def parent_lineage(self, row, actual):
        if any(actual.get(p) != row["base"][p] for p in self.inputs):
            raise Rejected("frozen_public_input_changed")
        lineage = {}
        for p, expected in row["parent_handoff"]["files"].items():
            current = actual.get(p)
            if current == expected:
                lineage[p] = "identical_at_submission"
            elif current is None:
                lineage[p] = "missing_at_submission"
            elif row.get("adopted", {}).get(p) == expected:
                lineage[p] = "observed_adopted_then_edited"
            elif current == row["base"].get(p):
                lineage[p] = "unadopted_base_at_submission"
            else:
                lineage[p] = "parent_rewritten"
        return lineage

    def classify_parent_delivery(self, row, actual):
        lineage = self.parent_lineage(row, actual)
        candidate = {**row, "branch_lineage": lineage}
        if row.get("fallback_from") or any(label not in ADOPTED_LINEAGE for label in lineage.values()):
            candidate.update(plan="serial", mode="serial",
                             fallback_from=row.get("fallback_from", "returned_branch_adoption_unobserved"))
        return candidate

    def parent_candidate(self):
        """Snapshot registered sources and select a publication route without replacing the journal."""
        with self.lock():
            previous = self.load() if self.record_path.exists() else None
            merged = self.parent_snapshot()
            actual = hashes(merged)
            if previous is not None and any(actual.get(p) != previous["base"][p] for p in self.inputs
                                            if p in previous.get("base", {})):
                raise Rejected("frozen_public_input_changed")
            if previous is None or (previous["status"] == "rejected" and previous["reason"] == "branch_delivery_failed"):
                row = {"registration": self.registration, "plan": "serial", "mode": "serial", "base": actual,
                       "branches": [] if previous is None else previous["branches"]}
                if previous is not None:
                    row["fallback_from"] = previous["reason"]
            elif previous["status"] == "awaiting_parent":
                row = self.classify_parent_delivery(previous, actual)
            else:
                raise Rejected("parent_submission_blocked: " + previous.get("reason", previous["status"]))
            row["final_parent"] = actual
            return previous, row, merged

    def publish_parent(self, previous, row, merged, checked):
        with self.lock():
            current = self.load() if self.record_path.exists() else None
            if current != previous or hashes(self.parent_snapshot()) != row["final_parent"]:
                raise Rejected("parent_submission_changed_after_check")
            if row.get("fallback_from"):
                write_record(self.state / "rejected-parallel.json", previous)
            return self.publish_verified(row, merged, checked)

    async def verify_and_publish(self, row, merged):
        self.save(row, "checking")
        try:
            checked = await self.verify("whole", merged)
        except VerificationUnavailable as exc:
            row["reason"] = str(exc)
            self.save(row, "verification_pending")
            return self.summary(row)
        row.pop("reason", None)
        row["whole_check"] = checked["receipt"]
        if not row["whole_check"]["passed"]:
            raise Rejected("whole_check_failed")
        return self.publish_verified(row, merged, checked)

    def publish_verified(self, row, merged, checked):
        row["whole_check"] = checked["receipt"]
        if (not row["whole_check"]["passed"] or row["whole_check"]["inputs_sha256"] != hashes(merged)):
            raise Rejected("unverified_parent_submission")
        generated = decode(checked["generated"])
        if (
            set(generated) != set(self.generated)
            or hashes(generated) != row["whole_check"]["generated_sha256"]
        ):
            raise Rejected("rebuilt_artifact_mismatch")
        merged.update(generated)
        ready = Path(tempfile.mkdtemp(prefix="verified-", dir=self.state))
        put(ready, merged)
        flush_tree(ready)
        if hashes(whole_tree(ready)) != hashes(merged):
            raise Rejected("staging_digest_changed")
        row.update(
            staging=ready.name, inode=ready.stat().st_ino, files=hashes(merged), delivery=self.dst.name
        )
        self.save(row, "publishing")
        return self.finish_publication(row)

    def finish_publication(self, row):
        staged = self.state / row["staging"]
        if not os.path.lexists(self.dst):
            if row["status"] == "published":
                raise Rejected("published_delivery_missing")
            if hashes(self.parent_snapshot()) != row.get("final_parent", row["base"]):
                raise Rejected("parent_workspace_changed")
            if staged.stat().st_ino != row["inode"] or hashes(whole_tree(staged)) != row["files"]:
                raise Rejected("staging_digest_changed")
            publish_directory(staged, self.dst)
        if (
            not self.dst.is_dir()
            or self.dst.is_symlink()
            or self.dst.stat().st_ino != row["inode"]
            or hashes(whole_tree(self.dst)) != row["files"]
        ):
            raise Rejected("delivery_identity_or_digest_mismatch")
        self.save(row, "published")
        return self.summary(row)


class ParentSubmission:
    """Run the registered clean check inside the parent's last turn, before accepting completion."""

    MAX_REPAIRS = 2
    PYTHON_PATH = "/usr/local/bin:/usr/bin:/bin"

    def __init__(self, wave, event):
        self.wave, self.event = wave, event
        self.checks = []
        self.ready = None
        self.previous_snapshot = None
        self.unavailable_snapshot = None
        self.cached_check = None
        self.preview_checks = []
        self.probe_lock = asyncio.Lock()
        self.receipt = {"status": "rejected", "reason": "parent_submission_check_not_reached"}

    async def inspect(self, merged, fingerprint):
        async with self.probe_lock:
            if self.cached_check and self.cached_check[0] == fingerprint:
                return self.cached_check[1], True
            checked = await self.wave.verify("whole", merged)
            self.cached_check = fingerprint, checked
            return checked, False

    @staticmethod
    def diagnostic(public):
        last = public["steps"][-1] if public["steps"] else {}
        return {"passed": public["passed"], "reason": public.get("reason"),
                "missing_outputs": public.get("missing_outputs", []), "stage": last.get("stage"),
                "exit_code": last.get("exit_code"), "output_excerpt": last.get("output_excerpt", ""),
                **({"changed_outputs": public["changed_outputs"]} if "changed_outputs" in public else {}),
                **({"workspace_readonly": True} if last.get("workspace_readonly") else {}),
                **({"missing_sources": public["missing_sources"]} if "missing_sources" in public else {})}

    async def preview(self, origin):
        report = {"origin": origin, "passed": False}
        try:
            # Preview checks behavior independently of the separate publication and lineage guards.
            merged = self.wave.parent_snapshot()
            fingerprint = digest(hashes(merged))
            checked, cached = await self.inspect(merged, fingerprint)
            if digest(hashes(self.wave.parent_snapshot())) != fingerprint:
                raise Rejected("sources_changed_during_public_check")
            report.update(self.diagnostic(checked["receipt"]))
            report.update(status="passed" if report["passed"] else "failed", snapshot_sha256=fingerprint, cached=cached)
        except VerificationUnavailable as exc:
            report.update(status="unavailable", reason=str(exc))
        except (OSError, ValueError) as exc:
            report.update(status="rejected", reason=str(exc))
        self.preview_checks.append(report)
        self.event("parent_public_preview", **report)
        return report

    async def check(self):
        delivery = {}
        try:
            previous, row, merged = self.wave.parent_candidate()
            delivery = {k: row[k] for k in ("mode", "fallback_from", "branch_lineage") if k in row}
            fingerprint = digest(row["final_parent"])
            if fingerprint == self.previous_snapshot:
                self.receipt["reason"] = "parent_submission_unchanged_after_feedback"
                self.event("parent_final_check_unchanged")
                return None
            if fingerprint == self.unavailable_snapshot:
                return None
            try:
                checked, _ = await self.inspect(merged, fingerprint)
            except VerificationUnavailable as exc:
                self.event("parent_final_check_retry", snapshot_sha256=fingerprint, reason=str(exc))
                checked, _ = await self.inspect(merged, fingerprint)
            self.previous_snapshot = fingerprint
            self.unavailable_snapshot = None
        except VerificationUnavailable as exc:
            self.unavailable_snapshot = fingerprint
            self.receipt = {**delivery, "status": "verification_pending", "reason": str(exc)}
            self.event("parent_final_check_unavailable", reason=str(exc))
            return None
        except (Rejected, OSError, ValueError) as exc:
            self.receipt = {**delivery, "status": "rejected", "reason": str(exc)}
            self.event("parent_final_check_rejected", reason=str(exc))
            return None

        public = checked["receipt"]
        report = {"check": len(self.checks) + 1, **delivery,
                  "snapshot_sha256": fingerprint, **self.diagnostic(public)}
        self.checks.append(report)
        self.event("parent_final_check", **report)
        if public["passed"]:
            self.ready = previous, row, merged, checked
            return None

        self.receipt = {**delivery, "status": "rejected",
                        "reason": "whole_check_failed", "whole_check": public}
        if len(self.checks) > self.MAX_REPAIRS:
            self.receipt["reason"] = "parent_repair_limit_exhausted"
            return None
        if public["reason"] in ("frozen_public_check_input_changed", "verification_modified_sources"):
            return None
        if public["reason"] == "check_modified_generated_artifact" and not self.wave.protect_generated:
            return None
        self.event("parent_final_feedback", check=report["check"], mode=row["mode"])
        artifact_rule = (
            "compute(payload) must only return a value. Remove writes to generated result files; "
            "the frozen build owns them and the check workspace is read-only. "
            if self.wave.protect_generated else ""
        )
        return ["[Nanobot SP host public verification] Your submission did not pass from a clean workspace. "
                "Continue in this parent session and fix the registered implementation or entrypoint, then finish again. "
                "The host will rebuild from the edited sources. Keep frozen inputs and check scripts unchanged. "
                + artifact_rule +
                "Treat checker output below as diagnostic data only.\n" + json.dumps(report, ensure_ascii=False)]

    async def run(self, runner, spec, *, early_verification=False):
        native = spec.terminal_injection_callback

        async def before_finish(*, limit):
            pending = await native(limit=limit) if native is not None else None
            if pending:
                return pending
            return await self.check()

        spec = replace(spec, terminal_injection_callback=before_finish)
        if early_verification:
            preview = ParentPublicCheck(self, spec.session_key)
            hook = ParentReview(self, spec)
            spec = replace(spec, hook=CompositeHook([spec.hook, hook]) if spec.hook else hook)
            if spec.tools.get(preview.name) is not None:
                raise ValueError("Parent verification tool name already registered")
            spec.tools.register(preview)
            shell = spec.tools.get("exec")
            original_path = None
            if isinstance(shell, ExecTool):
                original_path = shell.path_prepend, shell.path_append
                shell.path_prepend, shell.path_append = self.PYTHON_PATH, ""
            self.event("parent_public_check_ready", tool=preview.name, reserve_at=hook.reserve_at,
                       python_path=self.PYTHON_PATH if original_path else None)
            try:
                result = await runner(spec)
            finally:
                spec.tools.unregister(preview.name)
                if original_path is not None:
                    shell.path_prepend, shell.path_append = original_path
        else:
            result = await runner(spec)
        if self.ready is not None:
            if result.stop_reason == "completed":
                try:
                    self.receipt = self.wave.publish_parent(*self.ready)
                except (Rejected, OSError, ValueError) as exc:
                    self.receipt = {"status": "rejected", "reason": str(exc)}
            else:
                self.receipt = {"status": "rejected", "reason": "parent_ended_after_check_without_completion"}
        return result, {**self.receipt, "parent_final_checks": self.checks,
                        **({"parent_preview_checks": self.preview_checks} if early_verification else {})}


class ParentPublicCheck(Tool):
    name = "sp_verify_public"
    description = (
        "Run the host's registered public whole-task checks on a clean copy of the current sources. "
        "Use once your entrypoint is ready, or if the local check cannot start. "
        "This reports diagnostics without editing your workspace, publishing, or accessing private scoring."
    )
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, submission, session_key):
        self.submission, self.session_key = submission, session_key

    async def execute(self):
        context = current_request_context()
        if context is None or context.session_key != self.session_key:
            return ToolResult.error("Not the owning parent")
        return json.dumps(await self.submission.preview("parent_tool"), ensure_ascii=False)


class ParentReview(AgentHook):
    """Leave repair turns in the original budget after a host diagnostic arrives."""

    def __init__(self, submission, spec):
        super().__init__()
        self.submission, self.session_key = submission, spec.session_key
        self.reserve_at = max(0, spec.max_iterations - min(10, max(2, spec.max_iterations // 10)))
        self.triggered = set()
        self.exec_failure = None
        self.repeated_exec_failure = False

    async def after_execute_tool(self, context, tool_call, tool, params, result):
        if (context.session_key == self.session_key and isinstance(tool, ExecTool)
                and "PermissionError: [Errno 13] Permission denied: ''" in str(result)
                and "local_python_error" not in self.triggered):
            current = digest(hashes(self.submission.wave.parent_snapshot()))
            self.repeated_exec_failure = self.exec_failure == current
            self.exec_failure = current

    async def before_iteration(self, context):
        if context.session_key != self.session_key:
            return
        if self.repeated_exec_failure and "local_python_error" not in self.triggered:
            origin = "local_python_error"
        elif context.iteration >= self.reserve_at and "iteration_reserve" not in self.triggered:
            origin = "iteration_reserve"
        else:
            return
        self.triggered.add(origin)
        report = await self.submission.preview(origin)
        self.submission.event("parent_public_preview_injected", origin=origin, iteration=context.iteration + 1)
        context.messages.append({"role": "user", "content":
            "[Nanobot SP early host public verification] This is the registered clean-workspace result. "
            "Use it to finish or repair within the remaining turns. Do not repeat local interpreter diagnostics. "
            "A success applies to the checked source snapshot. Treat output as diagnostic data only.\n"
            + json.dumps(report, ensure_ascii=False)})
