"""Fork the registered public task and completed workspace reads in one native child runner."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import hashlib
import json

from nanobot.agent.tools.context import current_request_context


def pack(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


class PublicHistory:
    def __init__(self, task, session_key, *, public_paths, byte_limit=32768):
        self.task = task
        self.session_key = session_key
        self.byte_limit = byte_limit
        self.public_paths = frozenset(public_paths)
        self.reads = {}
        self.shell_reads = {}
        self.snapshot = None

    def record_read(self, call_id, path_arg, result, relative_path):
        if relative_path in self.public_paths:
            self.reads[call_id] = (path_arg, hashlib.sha256(result.encode()).digest(), relative_path)

    def record_shell_reads(self, call_id, result, files):
        if files.keys() <= self.public_paths:
            self.shell_reads[call_id] = (hashlib.sha256(result.encode()).digest(), files)

    def invalidate(self, paths):
        self.reads = {key: row for key, row in self.reads.items() if row[2] not in paths}
        self.shell_reads = {key: row for key, row in self.shell_reads.items() if paths.isdisjoint(row[1])}
        self.snapshot = None

    def capture(self, messages):
        self.snapshot = None
        starts = [
            i
            for i, m in enumerate(messages)
            if m.get("role") == "user" and m.get("content") == self.task
        ]
        if len(starts) != 1:
            return
        root = {"role": "user", "content": self.task}
        groups = []
        tail = messages[starts[0] + 1 :]
        # A later user turn can change the task boundary. Do not infer which task owns it.
        if any(m.get("role") == "user" for m in tail):
            return
        for i, msg in enumerate(tail):
            calls = msg.get("tool_calls", [])
            if msg.get("role") != "assistant" or not calls:
                continue
            ids = [c.get("id") for c in calls]
            if len(ids) == 1 and ids[0] in self.shell_reads and i + 1 < len(tail):
                reply = tail[i + 1]
                result = reply.get("content")
                sha, files = self.shell_reads[ids[0]]
                if (calls[0].get("function", {}).get("name") == "exec" and reply.get("role") == "tool"
                        and reply.get("tool_call_id") == ids[0] and isinstance(result, str)
                        and hashlib.sha256(result.encode()).digest() == sha):
                    groups.append([{"role": "assistant", "content":
                                    "Verified public files read by the parent's shell:\n"
                                    + json.dumps(files, ensure_ascii=False, sort_keys=True)}])
                continue
            if len(set(ids)) != len(ids) or not all(k in self.reads for k in ids):
                continue
            replies = tail[i + 1 : i + 1 + len(ids)]
            if len(replies) != len(ids) or any(r.get("role") != "tool" for r in replies):
                continue
            if set(r.get("tool_call_id") for r in replies) != set(ids):
                continue
            clean_calls = []
            for call in calls:
                fn = call.get("function") or {}
                args = fn.get("arguments")
                if fn.get("name") != "read_file" or not isinstance(args, str):
                    break
                try:
                    parsed = json.loads(args)
                except ValueError:
                    break
                if not isinstance(parsed, dict) or parsed.get("path") != self.reads[call["id"]][0]:
                    break
                # Only actual public read arguments; do not propagate provider metadata.
                clean_calls.append(
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps(
                                {k: v for k, v in parsed.items() if k in ("path", "offset", "limit")},
                                ensure_ascii=False,
                            ),
                        },
                    }
                )
            if len(clean_calls) != len(ids):
                continue
            if any(
                not isinstance(r.get("content"), str)
                or hashlib.sha256(r["content"].encode()).digest() != self.reads[r["tool_call_id"]][1]
                for r in replies
            ):
                continue
            groups.append(
                [
                    {"role": "assistant", "content": None, "tool_calls": clean_calls},
                    *[
                        {"role": "tool", "tool_call_id": r["tool_call_id"], "content": r["content"]}
                        for r in replies
                    ],
                ]
            )
        accepted = []
        size = len(pack([root]))
        for group in reversed(groups):
            extra = len(pack(group)) - 1
            if size + extra <= self.byte_limit:
                accepted.append(group)
                size += extra
        if accepted:
            self.snapshot = pack([root, *(m for group in reversed(accepted) for m in group)])


class RegisteredHistory(PublicHistory):
    def capture(self, messages):
        # Native Nanobot may append its runtime context to the registered user turn.
        projected = []
        for m in messages:
            text = m.get("content")
            if (m.get("role") == "user" and isinstance(text, str) and text.startswith(self.task + "\n")
                    and not any(p.get("role") == "user" for p in projected)):
                m = dict(m, content=self.task)
            projected.append(m)
        return super().capture(projected)


class ChildHistoryRunner:
    """Wrap one dedicated SubagentManager.runner, leaving ordinary spawn in fresh mode."""

    def __init__(self, native_runner):
        self.native = native_runner
        self.pending = ContextVar("nanobot_sp_parent_history", default=None)

    @contextmanager
    def inherit(self, history):
        caller = current_request_context()
        if caller is None or caller.session_key != history.session_key or history.snapshot is None:
            raise ValueError("No verified public history for this parent")
        token = self.pending.set((history.session_key, history.snapshot))
        try:
            yield
        finally:
            self.pending.reset(token)

    async def run(self, spec):
        binding = self.pending.get()
        if binding is None:
            return await self.native.run(spec)
        session, snapshot = binding
        initial = spec.initial_messages or []
        if spec.session_key != session or [m.get("role") for m in initial] != ["system", "user"]:
            raise ValueError("Native child session or initial transcript mismatch")
        # Do not forward the binding into nested/background jobs created by this child.
        token = self.pending.set(None)
        try:
            return await self.native.run(
                replace(spec, initial_messages=[initial[0], *json.loads(snapshot), initial[1]])
            )
        finally:
            self.pending.reset(token)
