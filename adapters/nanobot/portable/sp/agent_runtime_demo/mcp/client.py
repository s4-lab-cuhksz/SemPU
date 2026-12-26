from __future__ import annotations

import asyncio
import os
import queue
import re
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Any

from agent_runtime_demo.mcp.config import MCPServerConfig
from agent_runtime_demo.tools.base import ToolCancelled, ToolExecutionContext


@dataclass(slots=True)
class _CallRequest:
    tool_name: str
    arguments: dict[str, Any]
    future: Future[dict[str, Any]]
    cancel_event: threading.Event | None = None


class MCPToolProxy:
    def __init__(
        self,
        connection: "_MCPServerConnection",
        remote_name: str,
        local_name: str,
        description: str,
        input_schema: dict[str, Any],
        annotations: dict[str, Any] | None = None,
    ):
        self.connection = connection
        self.remote_name = remote_name
        self.name = local_name
        self.description = description
        self.input_schema = input_schema
        self.mcp_annotations = dict(annotations or {})

        # MCP annotations such as readOnlyHint/destructiveHint are authored by
        # the remote server.  Preserve them for audit/UI use, but never promote
        # them into executable authorization or a parallel-safe declaration.
        self.parallel_safe = False
        self.read_only = False
        self.concurrency_key = f"mcp-server:{connection.config.name}"
        self.safety_hints = {
            "source": "mcp-tool-annotations",
            "trusted_for_authorization": False,
            "annotations": self.mcp_annotations,
        }

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
            },
        }

    def execute(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return self._call_with_safe_retry(arguments)

    def execute_with_context(
        self,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> dict[str, Any]:
        return self._call_with_safe_retry(
            arguments,
            cancel_event=context.cancel_event,
        )

    def _call_with_safe_retry(
        self,
        arguments: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        result = self.connection.call(
            self.remote_name,
            arguments,
            cancel_event=cancel_event,
        )
        if not _retryable_browser_navigation_failure(self.remote_name, result):
            return result

        retried = self.connection.call(
            self.remote_name,
            arguments,
            cancel_event=cancel_event,
        )
        if isinstance(retried, dict):
            retried = dict(retried)
            retried["client_retry"] = {
                "attempts": 2,
                "reason": "transient browser navigation failure",
            }
        return retried


def _retryable_browser_navigation_failure(
    tool_name: str,
    result: dict[str, Any],
) -> bool:
    """Retry only idempotent browser navigation failures, never mutating tools."""

    if tool_name != "browser_navigate" or result.get("ok") is not False:
        return False
    message = str(result.get("content") or "")
    return any(
        marker in message
        for marker in (
            "TimeoutError",
            "net::ERR_CONNECTION_RESET",
            "net::ERR_CONNECTION_TIMED_OUT",
            "net::ERR_TIMED_OUT",
        )
    )


class MCPClientManager:
    """Owns persistent stdio MCP sessions while exposing synchronous Tool objects."""

    def __init__(self, configs: list[MCPServerConfig], timeout_seconds: int = 30):
        self.connections = [
            _MCPServerConnection(config, timeout_seconds=timeout_seconds)
            for config in configs
        ]

    def connect(self) -> list[MCPToolProxy]:
        tools: list[MCPToolProxy] = []
        try:
            for connection in self.connections:
                tools.extend(connection.start())
        except Exception:
            self.close()
            raise
        names = [tool.name for tool in tools]
        if len(names) != len(set(names)):
            self.close()
            raise ValueError("MCP tool names collide after namespacing")
        return tools

    def close(self) -> None:
        for connection in reversed(self.connections):
            connection.close()


class _MCPServerConnection:
    def __init__(self, config: MCPServerConfig, timeout_seconds: int):
        self.config = config
        self.timeout_seconds = timeout_seconds
        self._requests: queue.Queue[_CallRequest | None] = queue.Queue()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._startup_error: BaseException | None = None
        self._tools: list[MCPToolProxy] = []

    def start(self) -> list[MCPToolProxy]:
        self._thread = threading.Thread(
            target=self._thread_main,
            name=f"mcp-{self.config.name}",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(self.timeout_seconds):
            raise TimeoutError(f"MCP server startup timed out: {self.config.name}")
        if self._startup_error is not None:
            raise RuntimeError(
                f"MCP server failed to start: {self.config.name}: {self._startup_error}"
            ) from self._startup_error
        return list(self._tools)

    def call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if self._thread is None or not self._thread.is_alive():
            raise RuntimeError(f"MCP server is not running: {self.config.name}")
        future: Future[dict[str, Any]] = Future()
        self._requests.put(_CallRequest(tool_name, arguments, future, cancel_event))
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            if cancel_event is not None and cancel_event.is_set():
                future.cancel()
                raise ToolCancelled(f"MCP call cancelled: {self.config.name}/{tool_name}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"MCP tool call timed out: {self.config.name}/{tool_name}"
                )
            try:
                return future.result(timeout=min(0.05, remaining))
            except FutureTimeoutError:
                continue

    def close(self) -> None:
        thread = self._thread
        if thread is None:
            return
        if thread.is_alive():
            self._requests.put(None)
            thread.join(timeout=self.timeout_seconds)
        self._thread = None

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._serve())
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()

    async def _serve(self) -> None:
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError as exc:
            raise RuntimeError(
                "MCP support is not installed; run: pip install -e '.[mcp]'"
            ) from exc

        env = os.environ.copy()
        env.update(self.config.env)
        params = StdioServerParameters(
            command=self.config.command,
            args=list(self.config.args),
            env=env,
            cwd=self.config.cwd,
        )
        async with stdio_client(params) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                response = await session.list_tools()
                discovered = response.tools
                if self.config.include_tools:
                    available = {tool.name for tool in discovered}
                    missing = set(self.config.include_tools) - available
                    if missing:
                        raise ValueError(
                            f"MCP server {self.config.name} did not expose configured tools: "
                            + ", ".join(sorted(missing))
                        )
                    discovered = [
                        tool for tool in discovered if tool.name in self.config.include_tools
                    ]
                self._tools = [self._make_proxy(tool) for tool in discovered]
                self._ready.set()
                while True:
                    request = await asyncio.to_thread(self._requests.get)
                    if request is None:
                        return
                    if request.future.cancelled() or (
                        request.cancel_event is not None and request.cancel_event.is_set()
                    ):
                        if not request.future.done():
                            request.future.set_exception(
                                ToolCancelled(
                                    f"MCP call cancelled before start: "
                                    f"{self.config.name}/{request.tool_name}"
                                )
                            )
                        continue
                    try:
                        call_task = asyncio.create_task(
                            session.call_tool(request.tool_name, request.arguments)
                        )
                        while not call_task.done():
                            if (
                                request.cancel_event is not None
                                and request.cancel_event.is_set()
                            ):
                                call_task.cancel()
                                try:
                                    await call_task
                                except BaseException:
                                    pass
                                raise ToolCancelled(
                                    f"MCP call cancelled: "
                                    f"{self.config.name}/{request.tool_name}"
                                )
                            await asyncio.sleep(0.05)
                        result = await call_task
                        if not request.future.done():
                            request.future.set_result(
                                _normalize_result(self.config.name, request.tool_name, result)
                            )
                    except BaseException as exc:
                        if not request.future.done():
                            request.future.set_exception(exc)

    def _make_proxy(self, tool: Any) -> MCPToolProxy:
        input_schema = getattr(tool, "inputSchema", None) or getattr(
            tool, "input_schema", None
        )
        if not isinstance(input_schema, dict):
            input_schema = {"type": "object", "properties": {}}
        return MCPToolProxy(
            connection=self,
            remote_name=tool.name,
            local_name=_namespaced_name(self.config.name, tool.name),
            description=tool.description or f"MCP tool {tool.name} from {self.config.name}",
            input_schema=input_schema,
            annotations=_tool_annotations(tool),
        )


def _namespaced_name(server: str, tool: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_-]", "_", f"mcp__{server}__{tool}")
    return normalized[:64]


def _tool_annotations(tool: Any) -> dict[str, Any]:
    annotations = getattr(tool, "annotations", None)
    if annotations is None:
        return {}
    if isinstance(annotations, dict):
        return dict(annotations)
    model_dump = getattr(annotations, "model_dump", None)
    if callable(model_dump):
        payload = model_dump(mode="json", by_alias=True, exclude_none=True)
        return payload if isinstance(payload, dict) else {}
    return {}


def _normalize_result(server: str, tool: str, result: Any) -> dict[str, Any]:
    payload = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    is_error = bool(payload.pop("isError", False))
    structured = payload.pop("structuredContent", None)
    return {
        "ok": not is_error,
        "server": server,
        "tool": tool,
        "content": payload.get("content", []),
        "structured_content": structured,
    }
