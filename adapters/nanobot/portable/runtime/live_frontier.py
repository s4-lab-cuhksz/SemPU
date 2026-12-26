"""Nanobot parent hook for one SP wave. All facts come from this run's visible workspace."""

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat

from agent_runtime_demo.dynamic_frontier import build_dynamic_frontier, canonical_work_unit_id
from agent_runtime_demo.parallel_control_v2 import (
    ConfigV2,
    ControllerV2,
    DecisionContextV2,
    V2_TOOL,
    _requires_external_contract,
)
from agent_runtime_demo.qwen_frontier_predictor import (
    Qwen32BFrontierPredictor,
    compact_input,
    project_branch_profiles,
)
from nanobot.agent.hook import AgentHook, CompositeHook
from nanobot.agent.runner import AgentRunner
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.context import current_request_context
from nanobot.agent.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from nanobot.agent.tools.registry import is_tool_error_result
from nanobot.agent.tools.shell import ExecTool

from offer_bridge import NanobotOfferBridge, ParentChoice


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def relative(name):
    if (
        not isinstance(name, str)
        or not name
        or name.startswith(("~", "/"))
        or "\\" in name
        or ":" in name
        or any(s in ("", ".", "..") for s in name.split("/"))
    ):
        raise ValueError("Expected a workspace-relative file path")
    return name


def file_version(root, name):
    """Hash a regular file without following links, including intermediate directories."""
    return workspace_file(root, name)


def workspace_file(root, name, *, byte_limit=None):
    """Return a digest, or a bounded byte snapshot from the same safe file descriptor."""
    parts = PurePosixPath(relative(name)).parts
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb", buffering=0) as f:
            initial = os.fstat(f.fileno())
            if not stat.S_ISREG(initial.st_mode):
                raise ValueError("Expected a regular workspace file")
            if byte_limit is None:
                value = hashlib.file_digest(f, "sha256").hexdigest()
            else:
                value = f.read(byte_limit + 1)
                if len(value) > byte_limit:
                    raise ValueError("Public evidence exceeds its byte limit")
            final = os.fstat(f.fileno())
            if (initial.st_size, initial.st_ctime_ns) != (final.st_size, final.st_ctime_ns):
                raise ValueError("File changed while hashing")
            return value
    except FileNotFoundError:
        return None
    finally:
        os.close(directory)


class NanobotValuePredictor(Qwen32BFrontierPredictor):
    """Keep the SP value rubric and response decoder; project actual Nanobot state on the wire."""

    def build_input(self, context):
        verified = deepcopy(context.frontier_memory["verified_classifier_state"])
        view = {
            "schema_version": "nanobot-sp-live-input/v1",
            "original_task": context.task,
            "current_frontier": deepcopy(verified["dynamic_frontier"]),
            "cumulative_verified_state": verified,
            "cumulative_real_tool_evidence": list(context.observations),
            "latest_real_tool_delta": list(context.frontier_memory["latest_real_tool_delta"]),
            "programmatic_compact_state": compact_input(context),
        }
        project_branch_profiles(view, include=self.include_branch_profiles)
        return view


STRING = {"type": "string", "minLength": 1}
PATHS = {"type": "array", "items": STRING, "minItems": 1, "maxItems": 12, "uniqueItems": True}
CLAIM = {
    "type": "object",
    "additionalProperties": False,
    "required": ["work_unit_id", "goal", "read_set", "write_set", "required_artifacts", "focused_check"],
    "properties": {
        "work_unit_id": STRING,
        "goal": STRING,
        "read_set": PATHS,
        "write_set": PATHS,
        "required_artifacts": PATHS,
        "focused_check": STRING,
        "needs": {"type": "array", "items": STRING, "maxItems": 6},
        "difficulty": {"type": "string", "enum": ["low", "medium", "high"]},
        "length": {"type": "string", "enum": ["short", "medium", "long"]},
    },
}


class ReportFrontier(Tool):
    name = "sp_report_frontier"
    description = (
        "Report the current independent remaining work, grounded in files you have read. "
        "Replace the prior report; use an empty list when serial work is preferable. "
        "Give concrete output files, local checks, dependencies and any supported load estimates."
    )
    parameters = {
        "type": "object",
        "additionalProperties": False,
        "required": ["units", "parent_remaining"],
        "properties": {
            "units": {"type": "array", "maxItems": 8, "items": CLAIM},
            "parent_remaining": {"type": "string", "maxLength": 1000},
        },
    }

    def __init__(self, live):
        self.live = live

    async def execute(self, units, parent_remaining):
        if not self.live.owned():
            return ToolResult.error("Not the owning parent")
        return json.dumps(self.live.report(units, parent_remaining), ensure_ascii=False)


class CurrentChoice(ParentChoice):
    def __init__(self, live):
        super().__init__(live.bridge)
        self.live = live

    async def execute(self, state_revision, **arguments):
        if not self.live.owned():
            return ToolResult.error("Not the owning parent")
        # Recheck now as the filesystem can also change after the last model request started.
        self.live.invalidate_changes()
        return await super().execute(state_revision, **arguments)


class ParentFrontier(AgentHook):
    """Install on a private root registry/runner. Never install this hook on native children."""

    _reraise = True

    def __init__(
        self,
        *,
        registry,
        controller,
        owner,
        session_key,
        task,
        workspace,
        contract_paths,
        execute_plan,
        history=None,
        public_checks=None,
    ):
        super().__init__(reraise=True)
        if registry.has(ReportFrontier.name):
            raise ValueError("Frontier tool already installed")
        if history is not None and (history.task != task or history.session_key != session_key):
            raise ValueError("Public history belongs to another parent or task")
        self.root = Path(workspace).resolve(strict=True)
        self.task = task
        self.contract_paths = {relative(p) for p in contract_paths}
        self.history = history
        self.external_executor = execute_plan
        self.bridge = NanobotOfferBridge(
            registry=registry,
            controller=controller,
            owner=owner,
            session_key=session_key,
            execute_plan=self.execute,
        )
        self.registry = registry
        self.before_reads = {}
        self.public_checks = {
            command: tuple(relative(p) for p in paths)
            for command, paths in (public_checks or {}).items()
        }
        self.before_checks = {}
        self.check_receipts = {}
        self.reads = {}
        self.written = {}
        self.claims = []
        self.bound_versions = {}
        self.parent_remaining = ""
        self.last_signature = None
        self.last_evidence = {}
        self.step = 0
        self.consumed = False
        self.log = []
        self.last_report = None

    @classmethod
    def create(cls, *, predictor, mode="shadow", **kwargs):
        return cls(controller=ControllerV2(ConfigV2(mode=mode), predictor), **kwargs)

    async def run(self, spec):
        if (
            spec.tools is not self.registry
            or spec.session_key != self.bridge.session_key
            or spec.workspace is None
            or Path(spec.workspace).resolve() != self.root
            or not self.owned()
        ):
            raise ValueError(
                "Bind the private registry, workspace and parent request context before running"
            )
        turns = [m.get("content") for m in (spec.initial_messages or []) if m.get("role") == "user"]
        if (
            not turns
            or turns[-1] != self.task
            or turns.count(self.task) != 1
            or spec.transcript_input is not None
        ):
            raise ValueError("Expected the registered public task as the final, unambiguous user turn")
        hook = CompositeHook([spec.hook, self]) if spec.hook is not None else self
        try:
            return await AgentRunner().run(replace(spec, hook=hook))
        finally:
            self.finish()

    def owned(self):
        ctx = current_request_context()
        return (
            ctx is not None
            and ctx.session_key == self.bridge.session_key
            and not self.consumed
            and not self.bridge.closed
        )

    def clear_offer(self):
        self.bridge._retire()

    async def before_iteration(self, context):
        if context.session_key != self.bridge.session_key or not self.owned():
            return
        self.step = context.iteration
        self.bridge.advance(self.step)
        self.invalidate_changes()
        if self.last_report is not None:
            self.report(*self.last_report)
        if self.history is not None:
            self.history.capture(context.messages)

    def checked_path(self, tool, params):
        name = params.get("path")
        if not isinstance(name, str) or not name:
            raise ValueError("No file path")
        # Resolve according to the native tool too, so another bound workspace cannot supply evidence.
        full = Path(
            tool._resolve_read(name) if isinstance(tool, ReadFileTool) else tool._resolve_write(name)
        )
        rel = full.relative_to(self.root).as_posix()
        literal = Path(name)
        explicit = literal.relative_to(self.root).as_posix() if literal.is_absolute() else name
        if relative(rel) != relative(explicit.removeprefix("./")):
            raise ValueError("Native path and literal workspace path disagree")
        return rel

    async def before_execute_tool(self, context, tool_call, tool, params):
        if not self.owned():
            return
        if isinstance(tool, ExecTool) and set(params) == {"command"}:
            command = params["command"]
            paths = self.public_checks.get(command)
            if paths:
                prepared = tool._prepare_command(command, None)
                if not isinstance(prepared, str) and Path(prepared.cwd).resolve() == self.root:
                    try:
                        versions = {p: file_version(self.root, p) for p in paths}
                        if all(versions.values()):
                            self.before_checks[tool_call.id] = (command, versions)
                    except (ValueError, OSError):
                        pass
        if isinstance(tool, ReadFileTool):
            self.invalidate_changes()
            try:
                name = self.checked_path(tool, params)
                self.before_reads[tool_call.id] = (name, file_version(self.root, name))
            except (ValueError, OSError):
                self.before_reads.pop(tool_call.id, None)

    async def after_execute_tool(self, context, tool_call, tool, params, result):
        before = self.before_reads.pop(tool_call.id, None)
        checked = self.before_checks.pop(tool_call.id, None)
        if not self.owned() or is_tool_error_result(result):
            return
        self.invalidate_changes()
        if checked and isinstance(result, str):
            command, versions = checked
            trailer = re.search(r"\nExit code: (-?\d+)\s*\Z", result)
            try:
                stable = all(file_version(self.root, p) == sha for p, sha in versions.items())
            except (ValueError, OSError):
                stable = False
            if trailer and stable:
                code = int(trailer[1])
                receipt = {
                    "command": command,
                    "versions": versions,
                    "exit_code": code,
                    "output_sha256": digest(result),
                }
                self.check_receipts[command] = {**receipt, "evidence_id": digest(receipt)}
                self.log.append(
                    {"event": "public_check", "step": self.step, "command": command, "exit_code": code}
                )
        if isinstance(tool, (WriteFileTool, EditFileTool)):
            try:
                path = self.checked_path(tool, params)
                self.written[path] = {"path": path, "last_step": self.step}
            except (ValueError, OSError):
                pass
        if (
            before
            and isinstance(result, str)
            and not result.startswith("[File unchanged since last read:")
        ):
            name, previous = before
            try:
                current = file_version(self.root, name)
            except (ValueError, OSError):
                current = None
            if previous and current == previous:
                key = digest([name, current, result])
                self.reads[name] = {
                    "path": name,
                    "sha256": current,
                    "observation_level": "partial",
                    "evidence_id": key,
                    "result_excerpt": result[:480],
                }
                if self.history is not None:
                    self.history.record_read(tool_call.id, params["path"], result, name)
        self.invalidate_changes()
        # Publish the report tool only once, after initial real visible evidence.
        if self.reads and not self.registry.has(ReportFrontier.name):
            self.registry.register(ReportFrontier(self))

    async def on_execute_tool_error(self, context, tool_call, tool, params, error):
        self.before_reads.pop(tool_call.id, None)
        self.before_checks.pop(tool_call.id, None)

    def invalidate_changes(self):
        versions = {name: r["sha256"] for name, r in self.reads.items()} | self.bound_versions
        for receipt in self.check_receipts.values():
            versions.update(receipt["versions"])
        changed = set()
        for path, old in versions.items():
            try:
                if file_version(self.root, path) == old:
                    continue
            except (ValueError, OSError):
                pass
            changed.add(path)
        if changed:
            self.clear_offer()
            self.check_receipts = {
                cmd: r for cmd, r in self.check_receipts.items() if changed.isdisjoint(r["versions"])
            }
            if self.history is not None:
                self.history.invalidate(changed)
            for path in changed:
                self.reads.pop(path, None)
            self.claims = []
            self.bound_versions = {}
            self.last_signature = None
            self.last_report = None
            self.log.append({"event": "stale_evidence", "paths": sorted(changed)})
        if not self.reads and self.registry.has(ReportFrontier.name):
            self.registry.unregister(ReportFrontier.name)

    def report(self, units, parent_remaining):
        self.invalidate_changes()
        claims = []
        paths = set()
        for unit in units:
            for key in ("read_set", "write_set", "required_artifacts"):
                for name in unit[key]:
                    relative(name)
            # The upstream frontier compares paths case-insensitively. Linux evidence must also
            # match the literal filename on disk. Keep genuinely unobserved facts advisory.
            if any(
                name not in self.reads and name.casefold() in {p.casefold() for p in self.reads}
                for name in unit["read_set"]
            ):
                self.clear_offer()
                self.last_report = None
                self.last_signature = None
                return {"status": "case_mismatched_read"}
            paths.update(unit["write_set"])
            paths.update(unit["required_artifacts"])
            claims.append(
                {
                    **{k: v for k, v in unit.items() if k != "required_artifacts"},
                    "completion_contract": {"required_artifact_paths": unit["required_artifacts"]},
                }
            )
        ids = [canonical_work_unit_id(c["work_unit_id"]) for c in claims]
        if not all(ids) or len(ids) != len(set(ids)):
            raise ValueError("Work unit IDs must be unique after normalization")
        versions = {path: file_version(self.root, path) for path in paths}
        signature = digest(
            [claims, parent_remaining, self.reads, self.written, versions, self.check_receipts]
        )
        if signature == self.last_signature:
            return {"status": "unchanged_state", "offer_pending": self.bridge.offer is not None}
        self.claims, self.parent_remaining, self.bound_versions = claims, parent_remaining, versions
        self.last_report = (deepcopy(units), parent_remaining)
        self.last_signature = signature
        observed_contract = (
            self.contract_paths.issubset(self.reads)
            if self.contract_paths
            else not _requires_external_contract(self.task)
        )
        contract = {
            "status": "observed" if observed_contract else "unseen",
            "source": "registered workspace files" if self.contract_paths else "root task instruction",
            "paths": sorted(self.contract_paths),
        }
        tool_state = {
            "discovered_input_artifacts": list(self.reads.values()),
            "written_artifacts": list(self.written.values()),
            "public_checks": list(self.check_receipts.values()),
        }
        reported = {"ready_claims": claims, "parent_remaining": parent_remaining}
        frontier = build_dynamic_frontier(self.task, contract, tool_state, reported, step=self.step)
        evidence = tuple(
            {
                "evidence_id": v["evidence_id"],
                "tool": v.get("source", "read_file"),
                "arguments": {"path": name},
                "result": {"sha256": v["sha256"], "excerpt": v["result_excerpt"]},
            }
            for name, v in sorted(self.reads.items())
        )
        delta = [
            r for r in evidence if self.last_evidence.get(r["arguments"]["path"]) != r["evidence_id"]
        ]
        self.last_evidence = {r["arguments"]["path"]: r["evidence_id"] for r in evidence}
        self.log.append(
            {
                "event": "frontier",
                "width": frontier["safe_width"],
                "signature": signature,
                "rejections": frontier["rejection_counts"],
                "conflicts": frontier["conflict_matrix"],
            }
        )
        if frontier["safe_width"] < 2:
            self.clear_offer()
            return {
                "status": "insufficient_ready_work",
                "width": frontier["safe_width"],
                "rejections": frontier["rejection_counts"],
                "conflicts": frontier["conflict_matrix"],
            }
        run, task, scope = self.bridge.owner
        verified = {
            "verified_contract_state": contract,
            "dynamic_frontier": frontier,
            "verified_tool_state": tool_state,
            "llm_reported_state": reported,
        }
        context = DecisionContextV2(
            run_id=run,
            task_id=task,
            scope_id=scope,
            node_id=scope,
            step=self.step,
            event="tool_results",
            task=self.task,
            observations=evidence,
            dag_nodes=(),
            tool_names=tuple(name for name in self.registry.tool_names if name != V2_TOOL),
            expansions=0,
            remaining_expansions=1,
            maximum_width=2,
            fact_digest=signature,
            pending_offer=self.bridge.offer is not None,
            frontier_memory={"verified_classifier_state": verified, "latest_real_tool_delta": delta},
        )
        offer = self.bridge.observe(context)
        if offer:
            self.registry.register(CurrentChoice(self))
        return {"status": self.bridge.events[-1]["reason"], "width": frontier["safe_width"]}

    async def execute(self, plan):
        self.consumed = True
        self.registry.unregister(ReportFrontier.name)
        return await self.external_executor(plan)

    def finish(self):
        self.registry.unregister(ReportFrontier.name)
        self.bridge.finish()
