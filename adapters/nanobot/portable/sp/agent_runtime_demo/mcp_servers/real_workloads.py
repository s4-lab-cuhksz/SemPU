from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any


READ_ONLY_SQL = re.compile(r"^\s*(select|with|explain|pragma|show)\b", re.IGNORECASE)
DENIED_SQL = re.compile(
    r"\b(insert|update|delete|replace|create|alter|drop|truncate|attach|detach|vacuum|reindex|grant|revoke|copy)\b",
    re.IGNORECASE,
)
IGNORED_COPY_NAMES = {
    ".git",
    ".venv",
    ".venv-benchmarks",
    ".venv-mcp-servers",
    ".mcp-node",
    ".services",
    "__pycache__",
    "node_modules",
    "outputs",
    "run_logs",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Real-workload MCP tools for SemServe benchmarks")
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--sqlite-path", type=Path, required=True)
    parser.add_argument("--qdrant-url", default="http://127.0.0.1:6333")
    parser.add_argument("--qdrant-collection", default="semserve_real_tools")
    parser.add_argument("--sandbox-root", type=Path, required=True)
    return parser


def _result(types: Any, payload: dict[str, Any], *, error: bool = False):
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structuredContent=payload,
        isError=error,
    )


def _inside(root: Path, raw: str, *, must_exist: bool = True) -> Path:
    root = root.resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve(strict=must_exist)
    if not resolved.is_relative_to(root):
        raise ValueError(f"path escapes workspace: {raw}")
    return resolved


def _validate_read_only_sql(query: str) -> str:
    query = query.strip()
    if not query or not READ_ONLY_SQL.match(query):
        raise ValueError("only SELECT/WITH/EXPLAIN/PRAGMA/SHOW statements are allowed")
    if DENIED_SQL.search(query):
        raise ValueError("mutating SQL is forbidden")
    without_trailing = query.rstrip().rstrip(";")
    if ";" in without_trailing:
        raise ValueError("multiple SQL statements are forbidden")
    return without_trailing


def _sqlite_query(db_path: Path, query: str, params: list[Any], limit: int) -> dict[str, Any]:
    query = _validate_read_only_sql(query)
    started = time.perf_counter()
    uri = f"file:{db_path.as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        connection.execute("PRAGMA query_only=ON")
        cursor = connection.execute(query, params)
        columns = [item[0] for item in (cursor.description or [])]
        rows = cursor.fetchmany(limit + 1)
        truncated = len(rows) > limit
        rows = rows[:limit]
        return {
            "ok": True,
            "database": db_path.name,
            "columns": columns,
            "rows": [list(row) for row in rows],
            "row_count": len(rows),
            "truncated": truncated,
            "elapsed_seconds": round(time.perf_counter() - started, 6),
            "read_only": True,
        }
    finally:
        connection.close()


def _postgres_query(dsn: str, query: str, params: list[Any], limit: int) -> dict[str, Any]:
    query = _validate_read_only_sql(query)
    if not dsn or dsn.startswith("${"):
        raise RuntimeError("SEMSERVE_POSTGRES_DSN is not configured")
    import psycopg

    started = time.perf_counter()
    with psycopg.connect(dsn, connect_timeout=10) as connection:
        connection.read_only = True
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '30s'")
            cursor.execute(query, params)
            columns = [item.name for item in (cursor.description or [])]
            rows = cursor.fetchmany(limit + 1)
    truncated = len(rows) > limit
    return {
        "ok": True,
        "columns": columns,
        "rows": [list(row) for row in rows[:limit]],
        "row_count": min(len(rows), limit),
        "truncated": truncated,
        "elapsed_seconds": round(time.perf_counter() - started, 6),
        "read_only": True,
    }


def _hash_embedding(text: str, size: int = 64) -> list[float]:
    vector = [0.0] * size
    tokens = re.findall(r"[\w-]+", text.casefold(), flags=re.UNICODE)
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % size
        sign = 1.0 if digest[4] & 1 else -1.0
        vector[index] += sign
    norm = sum(item * item for item in vector) ** 0.5
    return [item / norm for item in vector] if norm else vector


def _qdrant_search(url: str, collection: str, text: str, limit: int) -> dict[str, Any]:
    from qdrant_client import QdrantClient

    started = time.perf_counter()
    client = QdrantClient(url=url, timeout=30)
    response = client.query_points(
        collection_name=collection,
        query=_hash_embedding(text),
        limit=limit,
        with_payload=True,
    )
    points = []
    for point in response.points:
        points.append({
            "id": point.id,
            "score": point.score,
            "payload": point.payload or {},
        })
    return {
        "ok": True,
        "collection": collection,
        "query": text,
        "embedding": "deterministic-hash-v1-64d",
        "points": points,
        "elapsed_seconds": round(time.perf_counter() - started, 6),
    }


def _copy_project(source: Path, sandbox_root: Path) -> tuple[tempfile.TemporaryDirectory[str], Path]:
    sandbox_root.mkdir(parents=True, exist_ok=True)
    holder = tempfile.TemporaryDirectory(prefix="semserve-tool-", dir=sandbox_root)
    target = Path(holder.name) / "project"
    shutil.copytree(
        source,
        target,
        ignore=shutil.ignore_patterns(*IGNORED_COPY_NAMES),
        symlinks=False,
    )
    return holder, target


def _run_isolated(
    workspace: Path,
    sandbox_root: Path,
    project_path: str,
    command: list[str],
    timeout_seconds: int,
) -> dict[str, Any]:
    source = _inside(workspace, project_path)
    if not source.is_dir():
        raise ValueError("project_path must be a directory")
    holder, target = _copy_project(source, sandbox_root)
    started = time.perf_counter()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", "C.UTF-8"),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TMPDIR": str(Path(holder.name) / "tmp"),
    }
    if os.environ.get("HOME"):
        env["HOME"] = os.environ["HOME"]
    Path(env["TMPDIR"]).mkdir()
    try:
        completed = subprocess.run(
            command,
            cwd=target,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout_seconds,
            check=False,
        )
        return {
            "ok": completed.returncode == 0,
            "returncode": completed.returncode,
            "command": command,
            "output": completed.stdout[-20000:],
            "elapsed_seconds": round(time.perf_counter() - started, 6),
            "sandboxed_copy": True,
            "network_isolated": False,
        }
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        return {
            "ok": False,
            "error": "timeout",
            "command": command,
            "output": output[-20000:],
            "elapsed_seconds": round(time.perf_counter() - started, 6),
            "sandboxed_copy": True,
            "network_isolated": False,
        }
    finally:
        holder.cleanup()


def _shell_command(operation: str) -> list[str]:
    """Return an audited argv vector; never execute model text through a shell."""
    commands = {
        "list_files": [
            shutil.which("find") or "/usr/bin/find",
            ".",
            "-maxdepth",
            "4",
            "-type",
            "f",
            "-print",
        ],
        "python_version": [str(Path(sys_executable())), "--version"],
        "compileall": [str(Path(sys_executable())), "-m", "compileall", "-q", "."],
        "pytest_collect": [str(Path(sys_executable())), "-m", "pytest", "--collect-only", "-q"],
    }
    if operation not in commands:
        raise ValueError(f"unsupported shell operation: {operation}")
    return commands[operation]


def create_server(
    workspace: Path,
    sqlite_path: Path,
    qdrant_url: str,
    qdrant_collection: str,
    sandbox_root: Path,
):
    from mcp import types
    from mcp.server import Server

    workspace = workspace.resolve()
    sqlite_path = _inside(workspace, str(sqlite_path), must_exist=True)
    sandbox_root = sandbox_root.resolve()
    server = Server("semserve-real-workloads", version="0.1.0")
    read_only = types.ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
    execution = types.ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name="sqlite_query",
                description="Execute one read-only query against the benchmark SQLite database.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1},
                        "params": {"type": "array", "default": []},
                        "max_rows": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                annotations=read_only,
            ),
            types.Tool(
                name="postgres_query",
                description="Execute one read-only query against SEMSERVE_POSTGRES_DSN when configured.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1},
                        "params": {"type": "array", "default": []},
                        "max_rows": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                annotations=read_only,
            ),
            types.Tool(
                name="qdrant_search",
                description="Search the local Qdrant benchmark collection using a deterministic 64-dimensional text embedding.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1},
                        "collection": {"type": "string", "minLength": 1},
                        "max_results": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                annotations=read_only,
            ),
            types.Tool(
                name="run_shell",
                description=(
                    "Run one audited shell-like operation in a temporary copy of a workspace "
                    "project. No command string is interpreted by a shell."
                ),
                inputSchema={
                    "type": "object",
                    "properties": {
                        "project_path": {"type": "string", "default": "."},
                        "operation": {
                            "type": "string",
                            "enum": ["list_files", "python_version", "compileall", "pytest_collect"],
                        },
                        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 300, "default": 60},
                    },
                    "required": ["operation"],
                    "additionalProperties": False,
                },
                annotations=execution,
            ),
            types.Tool(
                name="run_pytest",
                description="Copy a workspace project into a temporary sandbox and run pytest there.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "project_path": {"type": "string", "default": "."},
                        "test_path": {"type": "string", "default": "tests"},
                        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 600, "default": 120},
                    },
                    "additionalProperties": False,
                },
                annotations=execution,
            ),
            types.Tool(
                name="build_project",
                description="Copy a workspace project into a temporary sandbox and run compileall or wheel build there.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "project_path": {"type": "string", "default": "."},
                        "backend": {"type": "string", "enum": ["compileall", "wheel"], "default": "compileall"},
                        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 900, "default": 180},
                    },
                    "additionalProperties": False,
                },
                annotations=execution,
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any] | None):
        args = arguments or {}
        try:
            if name == "sqlite_query":
                payload = _sqlite_query(
                    sqlite_path,
                    str(args["query"]),
                    list(args.get("params") or []),
                    int(args.get("max_rows", 100)),
                )
            elif name == "postgres_query":
                payload = _postgres_query(
                    os.environ.get("SEMSERVE_POSTGRES_DSN", ""),
                    str(args["query"]),
                    list(args.get("params") or []),
                    int(args.get("max_rows", 100)),
                )
            elif name == "qdrant_search":
                payload = _qdrant_search(
                    qdrant_url,
                    str(args.get("collection") or qdrant_collection),
                    str(args["query"]),
                    int(args.get("max_results", 5)),
                )
            elif name == "run_shell":
                payload = _run_isolated(
                    workspace,
                    sandbox_root,
                    str(args.get("project_path") or "."),
                    _shell_command(str(args["operation"])),
                    int(args.get("timeout_seconds", 60)),
                )
                payload["operation"] = str(args["operation"])
                payload["command_policy"] = "fixed_allowlist_no_shell"
            elif name == "run_pytest":
                project_path = str(args.get("project_path") or ".")
                test_path = str(args.get("test_path") or "tests")
                if Path(test_path).is_absolute() or ".." in Path(test_path).parts:
                    raise ValueError("test_path must stay inside the copied project")
                payload = _run_isolated(
                    workspace,
                    sandbox_root,
                    project_path,
                    [str(Path(sys_executable())), "-m", "pytest", "-q", test_path],
                    int(args.get("timeout_seconds", 120)),
                )
            elif name == "build_project":
                backend = str(args.get("backend") or "compileall")
                if backend not in {"compileall", "wheel"}:
                    raise ValueError("backend must be compileall or wheel")
                if backend == "wheel":
                    command = [str(Path(sys_executable())), "-m", "build", "--wheel", "--no-isolation"]
                else:
                    command = [str(Path(sys_executable())), "-m", "compileall", "-q", "."]
                payload = _run_isolated(
                    workspace,
                    sandbox_root,
                    str(args.get("project_path") or "."),
                    command,
                    int(args.get("timeout_seconds", 180)),
                )
            else:
                raise ValueError(f"unknown tool: {name}")
            payload.setdefault("lane", os.environ.get("SEMSERVE_TOOL_LANE", "default"))
            payload.setdefault("latency_source", "measured_real_call")
            return _result(types, payload, error=not bool(payload.get("ok")))
        except Exception as exc:
            return _result(
                types,
                {"ok": False, "tool": name, "error": str(exc), "exception_type": type(exc).__name__},
                error=True,
            )

    return server


def sys_executable() -> str:
    import sys
    return sys.executable


async def run_server(args: argparse.Namespace) -> None:
    from mcp.server.stdio import stdio_server

    server = create_server(
        args.workspace,
        args.sqlite_path,
        args.qdrant_url,
        args.qdrant_collection,
        args.sandbox_root,
    )
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    args = build_parser().parse_args()
    asyncio.run(run_server(args))


if __name__ == "__main__":
    main()
