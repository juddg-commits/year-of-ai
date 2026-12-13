"""Start an installed mcp-fleet over stdio, list its tools through the MCP SDK's client, and check
they're exactly the TOML's. CI runs it on a wheel installed into a fresh venv. Free: no tool is called.

    python smoke.py --server /path/to/venv/bin/mcp-fleet --config ../../fleet.toml"""

import argparse
import asyncio
import sys
import time
import tomllib
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--server", required=True, help="the mcp-fleet command to start")
    p.add_argument("--config", required=True, help="the fleet.toml to serve")
    args = p.parse_args()
    config = Path(args.config).resolve()
    expected = tomllib.loads(config.read_text())["tools"]

    started = time.monotonic()
    params = StdioServerParameters(command=args.server, args=["--config", str(config)])
    async with Client(params) as client:
        tools = (await client.list_tools()).tools
    seconds = time.monotonic() - started

    names = [t.name for t in tools]
    problems = []
    if sorted(names) != sorted(expected):
        problems.append(f"tools {sorted(names)} != the TOML's {sorted(expected)}")
    for tool in tools:
        want = list(expected.get(tool.name, {}).get("args", {}))
        got = list(tool.input_schema.get("properties", {}))
        if got != want:
            problems.append(f"{tool.name}: arguments {got} != the TOML's {want}")
    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if not problems:
        print(f"OK: {len(names)} tools over stdio ({', '.join(names)}), started and listed in {seconds:.2f}s")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
