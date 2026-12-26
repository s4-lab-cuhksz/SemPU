"""Read-only handoff for the live frontier stage. Real materialization belongs to the join stage."""

import asyncio
import json

from nanobot.agent.subagent import SubagentManager
from nanobot.agent.tools.registry import is_tool_error_result
from nanobot.agent.tools.spawn import SpawnTool

from parent_history import ChildHistoryRunner


class InspectionManager(SubagentManager):
    def __init__(self, **options):
        super().__init__(**{**options, "restrict_to_workspace": True})
        self.runner = ChildHistoryRunner(self.runner)

    def _build_tools(self, **options):
        registry = super()._build_tools(**options)
        for name in list(registry.tool_names):
            if name != "read_file":
                registry.unregister(name)
        if not registry.has("read_file"):
            raise ValueError("Native workspace read tool unavailable")
        return registry

    async def inspect_plan(self, plan, history):
        spawn = SpawnTool(self)

        async def inspect(branch):
            contract = (
                branch.inputs.get("_runtime_implementation_contract")
                or branch.inputs.get("_runtime_frontier_contract")
                or {}
            )
            handoff = {
                "branch_id": branch.id,
                "work_unit": contract["candidate_id"],
                "task": branch.task,
                "verified_inputs": branch.inputs,
                "mode": "read_only_inspection",
                "instruction": "Inspect the specified files and return findings to the parent.",
            }
            try:
                result = await spawn.execute(
                    task=json.dumps(handoff, ensure_ascii=False), label=branch.id, wait=True
                )
            except Exception as exc:
                return {"branch": branch.id, "status": "error", "error_type": type(exc).__name__}
            return {
                "branch": branch.id,
                "status": "error" if is_tool_error_result(result) else "returned",
                "result": str(result),
            }

        with self.runner.inherit(history):
            return await asyncio.gather(*(inspect(branch) for branch in plan.subtasks))
