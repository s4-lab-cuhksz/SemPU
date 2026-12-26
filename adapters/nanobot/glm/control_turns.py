"""Registered-component SP control turns on the ordinary-mode metered provider."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from agent_runtime_demo.parallel_control_v2 import PredictionV2
from agent_runtime_demo.planning import InvalidTaskPlan
from nanobot.agent.tools.shell import ExecTool
from nanobot.agent.tools.registry import is_tool_error_result

from live_frontier import CurrentChoice, ParentFrontier, ReportFrontier, digest, file_version, relative, workspace_file


VERSION = "bound-control-turns-v3"
CODEX_POLICY_VERSION = "codex-offer-policy-v1"
READINESS_POLICY_VERSION = "codex-offer-component-readiness-v1"
EVIDENCE_POLICY_VERSION = "codex-offer-component-readiness-v2"
DELIVERY_POLICY_VERSION = "codex-offer-component-readiness-v3"
READINESS_POLICIES = (READINESS_POLICY_VERSION, EVIDENCE_POLICY_VERSION, DELIVERY_POLICY_VERSION)
MAX_ATTEMPTS = 2
EVIDENCE_LIMIT = 16384
CAT_COMMAND = re.compile(r"(?:cd (?P<directory>[A-Za-z0-9_./-]+) && )?cat (?P<files>[A-Za-z0-9_./-]+(?: +[A-Za-z0-9_./-]+)*)")
REPORT_SYSTEM = (
    "Report independent unfinished work using only the offered component IDs. "
    "Call sp_report_frontier exactly once. An empty units list with a reason is valid. "
    "Leave whole-task integration and final validation in parent_remaining. "
    "The runtime binds file ownership from the observed public contract. "
    "Describe real remaining work, and give difficulty or length only if supported."
)
READINESS_SYSTEM = (
    "Assess every observed component in the supplied components map, one row per ID. "
    "Call sp_report_frontier exactly once. READY means an independent worker can START the "
    "remaining work now using the available inputs and its own files. A starter stub or "
    "NotImplementedError indicates outstanding work and does not by itself block starting. "
    "COMPLETED means the implementation is already delivered and current-version public "
    "check evidence confirms it. BLOCKED requires a concrete blocker such as an unread "
    "prerequisite, a dependency on another unfinished component, or edited files still "
    "awaiting validation. Judge readiness before expected parallel benefit. "
    "For every row give a concrete reason tied to a path, dependency, or check. Include a goal "
    "for each READY row. If zero rows are ready, give a separate no_ready_reason that accounts "
    "for the blockers or completed work, beyond saying there are no candidates. "
    "The parent keeps whole-task integration and final verification. File ownership is frozen."
)
DECISION_SYSTEM = (
    "Resolve the pending runtime offer before returning to coding. "
    "Call choose_execution_mode_v2 exactly once. You may accept with a concrete independent "
    "assignment for each offered component, or decline with a nonempty reason. "
    "The parent keeps integration and may verify and revise returned files."
)
FORCED_DECISION_SYSTEM = (
    "Resolve the pending runtime offer before returning to coding. "
    "This registration requires a parallel plan for an emitted offer. "
    "Call choose_execution_mode_v2 exactly once with mode=parallel, a nonempty reason, "
    "and a concrete independent assignment for each offered component. "
    "The parent keeps integration and may verify and revise returned files."
)


class FixedPositivePredictor:
    """Match Codex's forced-positive experiment. The controller still applies readiness guards."""

    def predict(self, context):
        return PredictionV2(action="parallel_ready", width=context.maximum_width,
                            model_version="runtime-fixed-positive-v1",
                            reason="Fixed positive value policy registered for the Codex comparison")


def object_schema(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def control_schema(name, description, parameters):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


class ControlFrontier(ParentFrontier):
    def __init__(self, *, ask_control, component_profiles, observe_adoption, forced_parallel=False,
                 review_readiness=False, pinned_readiness_inputs=None, **kwargs):
        super().__init__(**kwargs)
        self.ask_control = ask_control
        self.observe_adoption = observe_adoption
        self.forced_parallel = forced_parallel
        self.review_readiness = review_readiness
        self.seen_implementations = set()
        self.profiles = {p["work_unit_id"]: p for p in component_profiles}
        if len(self.profiles) != len(component_profiles):
            raise ValueError("Duplicate registered component")
        implementations = [path for p in component_profiles for path in p["write_set"]]
        if len(set(implementations)) != len(implementations):
            raise ValueError("Duplicate registered write owner")
        self.initial_versions = {p: file_version(self.root, p) for p in implementations}
        for profile in component_profiles:
            for path, sha in profile.get("initial_write_hashes", {}).items():
                if path not in profile["write_set"] or self.initial_versions[path] not in (None, sha):
                    raise ValueError("Registered implementation version differs")
                self.initial_versions[path] = sha
        self.attempted = False
        self.pinned_readiness_inputs = pinned_readiness_inputs
        self.shell_reads = {}
        self.discovery_paths = self.contract_paths | self.initial_versions.keys()
        if pinned_readiness_inputs is not None:
            if self.history is None or not pinned_readiness_inputs.keys() <= self.history.public_paths:
                raise ValueError("Pinned readiness inputs must be registered public paths")
            if "components.json" in pinned_readiness_inputs:
                self.discovery_paths.add("components.json")

    def eligible(self):
        if not self.contract_paths or not self.contract_paths.issubset(self.reads):
            return {}
        eligible = {}
        for key, profile in self.profiles.items():
            writes = profile["write_set"]
            reads = set(profile["read_set"] + writes)
            if (reads.issubset(self.reads) and not any(p in self.written for p in writes)
                    and (self.pinned_readiness_inputs is None or all(
                        self.pinned_readiness_inputs.get(p) == self.reads[p]["sha256"]
                        for p in self.contract_paths | set(profile["read_set"])
                    ))
                    and all(self.initial_versions[p] == self.reads[p]["sha256"] for p in writes)):
                eligible[key] = profile
        return eligible

    def record_evidence(self, path, data, source):
        sha = hashlib.sha256(data).hexdigest()
        excerpt = data.decode("utf-8")[:480]
        self.reads[path] = {"path": path, "sha256": sha, "observation_level": "partial",
                            "evidence_id": digest([source, path, sha]), "result_excerpt": excerpt, "source": source}

    def literal_cat(self, tool, params):
        if not isinstance(tool, ExecTool) or set(params) != {"command"}:
            return {}
        command = params["command"]
        match = CAT_COMMAND.fullmatch(command) if isinstance(command, str) else None
        if not match:
            return {}
        prepared = tool._prepare_command(command, None)
        if isinstance(prepared, str) or Path(prepared.cwd).resolve() != self.root:
            return {}
        if match["directory"] not in (None, ".", str(self.root)):
            return {}
        files = {}
        size = 0
        for argument in match["files"].split():
            if argument.startswith("-"):
                return {}
            path = Path(argument)
            name = path.relative_to(self.root).as_posix() if path.is_absolute() else argument.removeprefix("./")
            if relative(name) not in self.history.public_paths or name in files:
                return {}
            data = workspace_file(self.root, name, byte_limit=EVIDENCE_LIMIT - size)
            if data is None:
                return {}
            data.decode("utf-8")
            files[name] = data
            size += len(data)
        return files

    async def before_execute_tool(self, context, tool_call, tool, params):
        await super().before_execute_tool(context, tool_call, tool, params)
        if self.pinned_readiness_inputs is None or not self.owned():
            return
        try:
            files = self.literal_cat(tool, params)
        except (ValueError, OSError):
            return
        if files:
            self.shell_reads[tool_call.id] = files

    async def on_execute_tool_error(self, context, tool_call, tool, params, error):
        self.shell_reads.pop(tool_call.id, None)
        await super().on_execute_tool_error(context, tool_call, tool, params, error)

    def accept_shell_reads(self, call_id, files, result):
        if not files or not isinstance(result, str):
            return
        expected = b"".join(files.values()).decode("utf-8").replace("\r\n", "\n")
        if result != expected + "\n\nExit code: 0":
            return
        try:
            if any(file_version(self.root, p) != hashlib.sha256(data).hexdigest() for p, data in files.items()):
                return
        except (ValueError, OSError):
            return
        for path, data in files.items():
            self.record_evidence(path, data, "verified_shell_read")
        self.history.record_shell_reads(call_id, result, {p: d.decode("utf-8")[:480] for p, d in files.items()})

    def collect_registered_evidence(self):
        # Require actual discovery by the parent. Registry snapshots never establish discovery.
        anchors = [p for p in self.discovery_paths & self.reads.keys()
                   if self.reads[p].get("source") != "registered_snapshot"]
        if not anchors:
            return
        pins = {**self.pinned_readiness_inputs, **self.initial_versions}
        needed = self.contract_paths | set().union(*(set(p["read_set"] + p["write_set"])
                                                    for p in self.profiles.values()))
        added = []
        for path in sorted(needed - self.reads.keys()):
            if not pins.get(path) or path in self.written:
                continue
            try:
                data = workspace_file(self.root, path, byte_limit=EVIDENCE_LIMIT)
                if data is not None and hashlib.sha256(data).hexdigest() == pins[path]:
                    self.record_evidence(path, data, "registered_snapshot")
                    added.append(path)
            except (ValueError, OSError):
                continue
        if added:
            self.log.append({"event": "readiness_registered_snapshot", "anchors": sorted(anchors),
                             "paths": added, "step": self.step})

    async def after_execute_tool(self, context, tool_call, tool, params, result):
        shell = self.shell_reads.pop(tool_call.id, None)
        await super().after_execute_tool(context, tool_call, tool, params, result)
        if self.owned() and self.pinned_readiness_inputs is not None and not is_tool_error_result(result):
            self.accept_shell_reads(tool_call.id, shell, result)
        if self.review_readiness and context.session_key == self.bridge.session_key:
            self.seen_implementations.update(self.initial_versions.keys() & self.reads.keys())
        # In this registration reports are accepted only in the dedicated control turn.
        self.registry.unregister(ReportFrontier.name)

    def component_evidence(self):
        components = {}
        for key, profile in self.profiles.items():
            paths = set(profile["write_set"])
            seen = paths & self.seen_implementations
            if not seen:
                continue
            required = paths | set(profile["read_set"]) | self.contract_paths
            modified = sorted(p for p in paths if p in self.written or (
                p in self.reads and self.reads[p]["sha256"] != self.initial_versions[p]
            ))
            checks = [r["evidence_id"] for r in self.check_receipts.values()
                      if r["command"] == profile["focused_check"] and r["exit_code"] == 0
                      and required - self.contract_paths <= r["versions"].keys()]
            components[key] = {
                "work_files": sorted(paths), "observed_implementation_files": sorted(seen),
                "missing_current_reads": sorted(required - self.reads.keys()),
                "edited_work_files": modified, "successful_check_receipts": checks,
            }
        return components

    async def readiness_report(self, components, eligible, view, lease):
        text = {"type": "string", "minLength": 1, "maxLength": 1000}
        item = object_schema({
            "work_unit_id": {"type": "string", "enum": sorted(components)},
            "status": {"type": "string", "enum": ["ready", "blocked", "completed"]},
            "reason": text, "goal": text,
        }, ["work_unit_id", "status", "reason"])
        params = object_schema({
            "assessments": {"type": "array", "minItems": len(components),
                            "maxItems": len(components), "items": item},
            "parent_remaining": text, "no_ready_reason": text,
        }, ["assessments", "parent_remaining"])
        schema = control_schema(ReportFrontier.name, "Assess every observed component's readiness.", params)

        async def apply(call):
            if self.component_evidence() != components or self.eligible() != eligible:
                return "The component evidence changed. Do not report the old versions."
            validator = ReportFrontier(self)
            validator.parameters = params
            args = call.arguments
            if validator.validate_params(args) or not args["parent_remaining"].strip():
                return "Return one assessment per listed component and concrete parent work."
            assessments = args["assessments"]
            if {row["work_unit_id"] for row in assessments} != components.keys():
                return "Assess each component exactly once, including blocked and completed components."
            generic = {"none", "n/a", "no candidates", "no ready work", "no ready components", "无", "没有候选"}

            def specific(reason):
                return bool(reason.strip()) and reason.strip().strip(".。!").lower() not in generic

            units = []
            for row in assessments:
                key = row["work_unit_id"]
                status = row["status"]
                if not specific(row["reason"]):
                    return f"Give a concrete reason for {key}, citing a path, dependency, or check."
                if status == "completed" and not components[key]["successful_check_receipts"]:
                    return f"No current passing check proves {key} completed. Distinguish unfinished from completed."
                if status == "ready":
                    if key not in eligible or not row.get("goal", "").strip():
                        return f"{key} needs current registered inputs, intact ownership, and a concrete goal to be ready."
                    units.append({**eligible[key], "goal": row["goal"]})
                elif "goal" in row and self.pinned_readiness_inputs is None:
                    return f"Only a ready component may carry a delegation goal: {key}."
            reason = args.get("no_ready_reason", "")
            if not units and not specific(reason) and self.pinned_readiness_inputs is not None:
                reason = " | ".join(f'{row["work_unit_id"]}: {row["reason"]}' for row in assessments)
            if not units and not specific(reason):
                return "Zero ready components requires a concrete no_ready_reason explaining the per-component findings."
            if units and "no_ready_reason" in args:
                return "Omit no_ready_reason when at least one component is ready."
            result = self.report(units, args["parent_remaining"])
            self.log.append({"event": "control_report", "step": self.step, "assessments": assessments,
                             "component_evidence": components, "units": [u["work_unit_id"] for u in units],
                             "no_ready_reason": reason or None, "result": result})

        await self.sample("bound-report", READINESS_SYSTEM, {**view, "components": components}, schema, lease, apply)

    def finish(self):
        if self.review_readiness and not self.attempted:
            self.log.append({"event": "readiness_not_run", "reason": "no_observed_reporting_frontier",
                             "missing_contract_reads": sorted(self.contract_paths - self.reads.keys()),
                             "registered_components": sorted(self.profiles),
                             "observed_components": self.component_evidence()})
        super().finish()

    async def sample(self, role, system, view, schema, lease, apply):
        name = schema["function"]["name"]
        feedback = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            payload = {**view, "previous_error": feedback}
            response = await self.ask_control(role, [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ], schema)
            calls = response.tool_calls or []
            event = {"event": "control_turn", "role": role, "step": self.step,
                     "attempt": attempt, "input_sha256": digest(payload),
                     "returned_tools": [call.name for call in calls]}
            self.log.append(event)
            if response.finish_reason == "error":
                event["status"] = "provider_error"
                raise RuntimeError("Control request failed. Inspect the gateway ledger.")
            self.invalidate_changes()
            if not self.owned() or any(self.reads.get(p, {}).get("sha256") != h for p, h in lease.items()):
                event["status"] = "stale_evidence"
                return
            if response.finish_reason == "tool_calls" and len(calls) == 1 and calls[0].name == name:
                feedback = await apply(calls[0])
            else:
                feedback = "Return exactly one " + name + " call with complete arguments."
            event.update(status="applied" if feedback is None else "rejected", feedback=feedback)
            if feedback is None:
                return
        self.log.append({"event": "control_closed", "role": role, "reason": "repair_exhausted", "step": self.step})

    async def before_iteration(self, context):
        if context.session_key != self.bridge.session_key:
            return
        if self.consumed:
            self.observe_adoption()
            return
        if not self.owned():
            return
        if self.attempted:
            # Never refresh an Offer after leaving its dedicated decision turn.
            self.last_report = None
        await super().before_iteration(context)
        if self.attempted or not self.history or self.history.snapshot is None:
            return
        if self.pinned_readiness_inputs is not None:
            self.collect_registered_evidence()
            self.seen_implementations.update(self.initial_versions.keys() & self.reads.keys())
        eligible = self.eligible()
        components = {}
        if self.review_readiness:
            components = self.component_evidence()
            if not components or not self.contract_paths.issubset(self.reads):
                return
            # Give the parent time to finish reading prerequisites for a viable opening pair.
            if self.pinned_readiness_inputs is not None:
                if len(eligible) < 2:
                    return
            elif len(eligible) < min(2, len(self.profiles)) and not any(
                    item["edited_work_files"] for item in components.values()):
                return
        elif len(eligible) < 2:
            return
        self.attempted = True
        assert self.contract_paths <= self.history.public_paths
        scope = (self.profiles[k] for k in components) if self.review_readiness else eligible.values()
        paths = self.reads.keys() & set().union(*(set(p["read_set"] + p["write_set"]) for p in scope))
        paths |= self.contract_paths
        if not paths <= self.history.public_paths:
            raise ValueError("Control turn scope differs from registered public history")
        lease = {p: self.reads[p]["sha256"] for p in sorted(paths)}
        observed = [{"path": p, "excerpt": self.reads[p]["result_excerpt"],
                     **({"source": self.reads[p].get("source", "read_file")}
                        if self.pinned_readiness_inputs is not None else {})} for p in sorted(paths)]
        view = {"task": self.task, "observed": observed, "public_history": json.loads(self.history.snapshot),
                "component_implementations": {
                    k: p["write_set"][0] if len(p["write_set"]) == 1 else p["write_set"]
                    for k, p in eligible.items()
                }}
        if self.review_readiness:
            view.pop("component_implementations")
            await self.readiness_report(components, eligible, view, lease)
        else:
            await self.legacy_report(eligible, view, lease)
        ticket = self.bridge.offer
        if ticket is not None:
            try:
                await self.decide(context, ticket, lease)
            finally:
                if self.bridge.offer is ticket:
                    self.clear_offer()
        self.last_report = None

    async def legacy_report(self, eligible, view, lease):
        text = {"type": "string", "minLength": 1, "maxLength": 1000}
        unit = object_schema({
            "work_unit_id": {"type": "string", "enum": sorted(eligible)}, "goal": text,
            "difficulty": {"type": "string", "enum": ["low", "medium", "high"]},
            "length": {"type": "string", "enum": ["short", "medium", "long"]},
        }, ["work_unit_id", "goal"])
        schema = control_schema(ReportFrontier.name, "Report observed independent work or return an empty list.",
                                object_schema({"units": {"type": "array", "maxItems": len(eligible), "items": unit},
                                               "parent_remaining": text}, ["units", "parent_remaining"]))

        async def report(call):
            if self.eligible() != eligible:
                return "The eligible work changed. Report only current work."
            # Tool schemas constrain the wire; enforce the same schema locally.
            tool = ReportFrontier(self)
            tool.parameters = schema["function"]["parameters"]
            args = call.arguments
            if tool.validate_params(args) or not args["parent_remaining"].strip():
                return "Use only listed component IDs, a goal, and a parent_remaining reason. Omit file fields."
            units = args["units"]
            if (any(not u["goal"].strip() for u in units)
                    or len({u["work_unit_id"] for u in units}) != len(units)):
                return "Give each distinct proposed component a nonempty goal."
            claims = []
            for row in units:
                profile = eligible[row["work_unit_id"]]
                claim = {k: profile[k] for k in (
                    "work_unit_id", "goal", "read_set", "write_set", "required_artifacts", "focused_check"
                )}
                claims.append({**claim, **row})
            result = self.report(claims, args["parent_remaining"])
            self.log.append({"event": "control_report", "step": self.step,
                             "units": [u["work_unit_id"] for u in units], "result": result})

        await self.sample("bound-report", REPORT_SYSTEM, view, schema, lease, report)

    async def decide(self, context, ticket, lease):
        tool = CurrentChoice(self)
        candidates = {c["id"]: c for c in ticket.frontier_candidates}
        text = {"type": "string", "minLength": 1, "maxLength": 1000}
        item = object_schema({"candidate_id": {"type": "string", "enum": sorted(candidates)}, "task": text},
                             ["candidate_id", "task"])
        modes = ["parallel"] if self.forced_parallel else ["parallel", "serial", "decline"]
        required = ["offer_id", "state_revision", "mode", "reason"]
        if self.forced_parallel:
            required.append("assignments")
        params = object_schema({
            "offer_id": {"type": "string", "enum": [ticket.offer_id]},
            "state_revision": {"type": "string", "enum": [ticket.context_fingerprint]},
            "mode": {"type": "string", "enum": modes},
            "reason": text, "assignments": {"type": "array", "minItems": 2, "maxItems": 2, "items": item},
        }, required)
        description = ("Submit the parallel plan for this offer." if self.forced_parallel else
                       "Respond to this offer with two assignments or decline.")
        schema = control_schema(tool.name, description, params)
        view = {"task": self.task, "parent_remaining": self.parent_remaining,
                "offer_id": ticket.offer_id, "state_revision": ticket.context_fingerprint,
                "candidates": list(candidates.values())}

        async def apply(call):
            # Use the registered tool's validator on the control schema before binding a native plan.
            validator = ReportFrontier(self)
            validator.parameters = params
            args = deepcopy(call.arguments)
            used_ids = {c["id"] for m in context.messages for c in m.get("tool_calls") or []}
            if self.forced_parallel and isinstance(args, dict) and args.get("mode") != "parallel":
                return "This registration requires mode=parallel with two valid assignments for an emitted offer."
            if (validator.validate_params(args) or not args["reason"].strip() or not call.id
                    or call.id in used_ids or self.bridge.offer is not ticket):
                return "Copy the current offer_id and revision; provide a valid mode and nonempty reason."
            assignments = args.pop("assignments", None)
            if args["mode"] == "parallel":
                ids = [a["candidate_id"] for a in assignments or []]
                if len(set(ids)) != 2 or any(not a["task"].strip() for a in assignments):
                    return "Assign two distinct offered components with nonempty tasks."
                args["plan"] = {
                    "policy_version": "semserve.dag-policy.v1", "join_policy": "all_terminal",
                    "failure_policy": "continue",
                    "acceptance_policy": {"operator": "all", "validators": [], "minimum_score": 0},
                    "subtasks": [{
                        "id": f"branch-{i}", "task": a["task"], "inputs": {}, "input_refs": [],
                        "depends_on": [], "completion_contract": candidates[a["candidate_id"]]["completion_contract"],
                    } for i, a in enumerate(assignments, 1)],
                }
            elif assignments is not None:
                return "Omit assignments when choosing serial or decline."
            try:
                result = await tool.execute(**args)
            except InvalidTaskPlan as exc:
                if self.bridge.offer is not ticket:
                    raise
                return str(exc)
            if is_tool_error_result(result):
                return "This offer can no longer be consumed."
            context.messages.extend([
                {"role": "assistant", "content": None, "tool_calls": [{
                    "id": call.id, "type": "function", "function": {
                        "name": call.name, "arguments": json.dumps(call.arguments, ensure_ascii=False)}}]},
                {"role": "tool", "tool_call_id": call.id, "content": result},
            ])

        system = FORCED_DECISION_SYSTEM if self.forced_parallel else DECISION_SYSTEM
        await self.sample("offer-decision", system, view, schema, lease, apply)
