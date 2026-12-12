"""Run the actual MCP server as a subprocess and save the report on stdout."""

import asyncio
import json
import sys
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).parent


async def run(case):
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "recovery.py")])
    async with stdio_client(params) as streams, ClientSession(*streams, read_timeout_seconds=timedelta(seconds=55)) as client:
        await client.initialize()
        tools = await client.list_tools()
        if [t.name for t in tools.tools] != ["check_recovery"]:
            raise RuntimeError("Unexpected tool inventory")
        result = await client.call_tool("check_recovery", case)
        if result.isError or not result.structuredContent:
            raise RuntimeError("MCP request rejected. Check inputs against case.json.")
        return result.structuredContent


if __name__ == "__main__":
    case = json.loads((ROOT / "case.json").read_text())
    if len(sys.argv) > 1:
        case["claim_eth"] = sys.argv[1]
    try:
        report = asyncio.run(run(case))
    except (ExceptionGroup, RuntimeError, OSError, TimeoutError):
        print("No verdict: check the MCP connection and case inputs.", file=sys.stderr)
        sys.exit(3)
    print(json.dumps(report, indent=2))
    sys.exit({"match": 0, "mismatch": 1, "incomplete": 2}[report["verdict"]])
