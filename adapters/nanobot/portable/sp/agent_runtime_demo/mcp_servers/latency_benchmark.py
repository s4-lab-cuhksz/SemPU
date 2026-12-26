from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Controlled read-only latency MCP server")
    parser.add_argument("--config", type=Path, required=True)
    return parser


def _load_cases(path: Path) -> dict[str, dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("mcp_cases") or {}
    if not isinstance(cases, dict):
        raise ValueError("mcp_cases must be an object")
    return cases


def create_server(config_path: Path):
    from mcp import types
    from mcp.server import Server

    cases = _load_cases(config_path)

    server = Server("agent-runtime-latency-benchmark", version="0.1.0")

    @server.list_tools()
    async def list_tools():
        return [
                types.Tool(
                    name="bench_remote_mcp",
                    description="Controlled read-only remote MCP latency benchmark",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "case_id": {"type": "string", "enum": sorted(cases)},
                        },
                        "required": ["case_id"],
                        "additionalProperties": False,
                    },
                    annotations=types.ToolAnnotations(
                        readOnlyHint=True,
                        destructiveHint=False,
                        idempotentHint=True,
                        openWorldHint=False,
                    ),
                )
            ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]):
        if name != "bench_remote_mcp":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"unknown tool: {name}")],
                isError=True,
            )
        case_id = str((arguments or {}).get("case_id") or "")
        case = cases.get(case_id)
        if case is None:
            result = {"ok": False, "error": f"unknown case_id: {case_id}"}
            is_error = True
        else:
            delay_ms = float(case["delay_ms"])
            started = time.perf_counter()
            await asyncio.sleep(delay_ms / 1000.0)
            result = {
                "ok": True,
                "category": "remote_mcp",
                "case_id": case_id,
                "configured_delay_ms": delay_ms,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
                "result": str(case.get("payload") or case_id),
            }
            is_error = False
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structuredContent=result,
            isError=is_error,
        )

    return server


async def run_server(config_path: Path) -> None:
    from mcp.server.stdio import stdio_server

    server = create_server(config_path)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    args = build_parser().parse_args()
    asyncio.run(run_server(args.config))


if __name__ == "__main__":
    main()
