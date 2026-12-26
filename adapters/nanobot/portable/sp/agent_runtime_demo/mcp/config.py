from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class MCPServerConfig:
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    include_tools: tuple[str, ...] = ()


def load_mcp_config(path: Path, workspace: Path) -> list[MCPServerConfig]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    servers = payload.get("mcpServers")
    if not isinstance(servers, dict):
        raise ValueError("MCP config must contain an mcpServers object")
    project_server_python = (
        Path(sys.executable).parent.parent.parent / ".venv-mcp-servers" / "bin" / "python"
    )
    default_server_python = (
        str(project_server_python) if project_server_python.is_file() else sys.executable
    )
    replacements = {
        "${workspace}": str(workspace.resolve()),
        "${python}": sys.executable,
        "${mcp_server_python}": os.getenv(
            "MCP_SERVER_PYTHON", default_server_python
        ),
    }

    def expand(value: str) -> str:
        result = os.path.expandvars(value)
        for token, replacement in replacements.items():
            result = result.replace(token, replacement)
        return result

    configs: list[MCPServerConfig] = []
    for name, raw in servers.items():
        if not isinstance(raw, dict) or not isinstance(raw.get("command"), str):
            raise ValueError(f"Invalid MCP server config: {name}")
        args = raw.get("args", [])
        env = raw.get("env", {})
        if not isinstance(args, list) or not all(isinstance(item, str) for item in args):
            raise ValueError(f"MCP server args must be strings: {name}")
        if not isinstance(env, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in env.items()
        ):
            raise ValueError(f"MCP server env must be string pairs: {name}")
        cwd: Any = raw.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            raise ValueError(f"MCP server cwd must be a string: {name}")
        include_tools: Any = raw.get("includeTools", [])
        if not isinstance(include_tools, list) or not all(
            isinstance(item, str) and item for item in include_tools
        ):
            raise ValueError(f"MCP server includeTools must be non-empty strings: {name}")
        configs.append(
            MCPServerConfig(
                name=name,
                command=expand(raw["command"]),
                args=tuple(expand(item) for item in args),
                env={key: expand(value) for key, value in env.items()},
                cwd=expand(cwd) if cwd else None,
                include_tools=tuple(include_tools),
            )
        )
    return configs
