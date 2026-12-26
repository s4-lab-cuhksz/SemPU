"""Native Nanobot child tools bound to one SP candidate's private materialization."""

import json

from nanobot.agent.subagent import SubagentManager
from nanobot.agent.tools.filesystem import ReadFileTool, WriteFileTool, EditFileTool
from nanobot.agent.tools.registry import ToolRegistry, is_tool_error_result
from nanobot.agent.tools.spawn import SpawnTool
from nanobot.security.workspace_access import (
    build_workspace_scope,
    bind_workspace_scope,
    reset_workspace_scope,
)

from delivery_files import path_name
from parent_history import ChildHistoryRunner


class ScopedFiles:
    def __init__(self, root, permitted, touched):
        super().__init__(workspace=root, allowed_dir=root, restrict_to_workspace=True)
        self.root, self.permitted, self.touched = root, frozenset(permitted), touched

    def checked(self, name):
        if path_name(name) not in self.permitted:
            raise PermissionError(f"Outside this candidate's registered files: {name}")
        return name

    def _resolve_read(self, path):
        return super()._resolve_read(self.checked(path))

    def _resolve_write(self, path):
        return super()._resolve_write(self.checked(path))

    async def execute(self, **kwargs):
        result = await super().execute(**kwargs)
        if self.name in ("write_file", "edit_file") and not is_tool_error_result(result):
            self.touched.add(kwargs["path"])
        return result


class ScopedRead(ScopedFiles, ReadFileTool):
    pass


class ScopedWrite(ScopedFiles, WriteFileTool):
    pass


class ScopedEdit(ScopedFiles, EditFileTool):
    pass


class CodingChild(SubagentManager):
    def __init__(self, *, root, claim, on_start, **options):
        super().__init__(
            workspace=root, restrict_to_workspace=True, max_concurrent_subagents=1, **options
        )
        self.runner = ChildHistoryRunner(self.runner)
        self.root, self.claim = root, claim
        self.on_start = on_start
        self.writes = set()
        self.child_id = None
        self.native_stop = None

    def _build_tools(self, **kwargs):
        tools = ToolRegistry()
        owned = self.claim["owned"]
        tools.register(ScopedRead(self.root, [*owned, *self.claim["reads"]], self.writes))
        tools.register(ScopedWrite(self.root, owned, self.writes))
        tools.register(ScopedEdit(self.root, owned, self.writes))
        return tools

    async def _run_subagent(self, task_id, task, label, origin, status, *args, **kwargs):
        self.child_id = task_id
        self.on_start(task_id)
        try:
            return await super()._run_subagent(task_id, task, label, origin, status, *args, **kwargs)
        finally:
            self.native_stop = status.stop_reason

    async def deliver(self, history):
        scope = bind_workspace_scope(build_workspace_scope(self.root, "restricted"))
        try:
            with self.runner.inherit(history):
                reply = await SpawnTool(self).execute(
                    task=json.dumps(self.claim, ensure_ascii=False),
                    label=self.claim["candidate"],
                    wait=True,
                )
            return {
                "child_id": self.child_id,
                "native_stop": self.native_stop,
                "ok": self.native_stop == "completed" and not is_tool_error_result(reply),
                "message": str(reply),
                "writes": sorted(self.writes),
            }
        finally:
            reset_workspace_scope(scope)
            await self.close()
