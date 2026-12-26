from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from agent_runtime_demo.tools.workspace import build_workspace_tools


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Workspace-confined MCP server")
    parser.add_argument("--workspace", type=Path, required=True)
    return parser


def create_server(workspace_path: Path):
    try:
        from mcp import types
        from mcp.server import Server
    except ImportError as exc:
        raise RuntimeError(
            "MCP support is not installed; run: pip install -e '.[mcp]'"
        ) from exc

    tools = {tool.name: tool for tool in build_workspace_tools(workspace_path)}

    async def list_tools(_context, _params):
        definitions = []
        for tool in tools.values():
            function = tool.schema()["function"]
            definitions.append(
                types.Tool(
                    name=tool.name,
                    description=function["description"],
                    inputSchema=function["parameters"],
                    annotations=types.ToolAnnotations(
                        readOnlyHint=tool.name != "write_file",
                        destructiveHint=tool.name == "write_file",
                        idempotentHint=tool.name != "write_file",
                        openWorldHint=False,
                    ),
                )
            )
        return types.ListToolsResult(tools=definitions)

    async def call_tool(_context, params):
        tool = tools.get(params.name)
        if tool is None:
            result = {"ok": False, "error": f"Unknown tool: {params.name}"}
            is_error = True
        else:
            try:
                result = tool.execute(params.arguments or {})
                is_error = not bool(result.get("ok"))
            except Exception as exc:
                result = {
                    "ok": False,
                    "error": str(exc),
                    "exception_type": type(exc).__name__,
                }
                is_error = True
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(result, ensure_ascii=False))],
            structuredContent=result,
            isError=is_error,
        )

    return Server(
        "agent-runtime-workspace",
        version="0.1.0",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


async def run_server(workspace_path: Path) -> None:
    from mcp.server.stdio import stdio_server

    server = create_server(workspace_path)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main() -> None:
    args = build_parser().parse_args()
    asyncio.run(run_server(args.workspace))


if __name__ == "__main__":
    main()
