"""The numbers DESIGN.md reports, measured with a fake agent (free, no network, about a minute):
startup time, per-call overhead against running the same CLI directly (alternating, 20 each), time from a cancel to the
agent being gone, lines of code, and the test count. Writes runs/measure-<time>.json.

    .venv/bin/python measure.py"""

import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from importlib import metadata
from pathlib import Path

import anyio
from mcp import Client
from mcp.client.stdio import StdioServerParameters

HERE = Path(__file__).resolve().parent
CALLS = 20
STARTS = 10
CANCELS = 10

FAST_AGENT = """\
import json
print(json.dumps({"agent": "fake", "status": "ok", "output": "done", "cost_usd": 0, "seconds": 0, "artifacts": {}}))
"""
SLOW_AGENT = """\
import os, sys, time
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(60)
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return "Z" not in subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout


def summary(samples: list) -> dict:
    ms = sorted(s * 1000 for s in samples)
    return {"n": len(ms), "median_ms": round(statistics.median(ms), 1), "min_ms": round(ms[0], 1),
            "max_ms": round(ms[-1], 1)}


async def main() -> dict:
    folder = Path(tempfile.mkdtemp(prefix="mcp-fleet-measure-"))
    (folder / "fast.py").write_text(FAST_AGENT)
    (folder / "slow.py").write_text(SLOW_AGENT)
    (folder / "fleet.toml").write_text(textwrap.dedent(f"""
        [tools.fast]
        description = "Prints its result and exits."
        command = [{sys.executable!r}, "fast.py"]
        timeout_seconds = 30

        [tools.slow]
        description = "Writes its pid to a file and sleeps."
        command = [{sys.executable!r}, "slow.py"]
        timeout_seconds = 120
        [tools.slow.args.pid_file]
        type = "string"
        positional = true
    """))
    server = StdioServerParameters(command=sys.executable, args=["-m", "mcp_fleet", "--config", str(folder / "fleet.toml")],
                                   env={"PYTHONPATH": str(HERE)})

    starts = []
    for _ in range(STARTS):
        t = time.perf_counter()
        async with Client(server) as client:
            await client.list_tools()
            starts.append(time.perf_counter() - t)

    direct, through, cancels = [], [], []
    async with Client(server) as client:
        # Alternating, so the machine's drift lands on both sides alike.
        for _ in range(CALLS):
            t = time.perf_counter()
            proc = await asyncio.create_subprocess_exec(sys.executable, "fast.py", cwd=folder,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            await proc.communicate()
            direct.append(time.perf_counter() - t)
            t = time.perf_counter()
            result = await client.call_tool("fast", {})
            assert not result.is_error, result
            through.append(time.perf_counter() - t)

        for i in range(CANCELS):
            pid_file = folder / f"pid-{i}"
            with anyio.move_on_after(30) as scope:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(client.call_tool, "slow", {"pid_file": str(pid_file)})
                    while not pid_file.exists() or not pid_file.read_text():
                        await anyio.sleep(0.01)
                    pid = int(pid_file.read_text())
                    await anyio.sleep(0.2)
                    t = time.perf_counter()
                    tg.cancel_scope.cancel()      # the client sends notifications/cancelled
            assert not scope.cancelled_caught, "the cancel never happened"
            while alive(pid) and time.perf_counter() - t < 30:
                await anyio.sleep(0.005)
            assert not alive(pid), f"agent {pid} still running 30 s after the cancel"
            cancels.append(time.perf_counter() - t)

    code = {p.name: len(p.read_text().splitlines()) for p in sorted((HERE / "mcp_fleet").glob("*.py"))}
    tests = unittest.TestLoader().discover(str(HERE / "tests"), top_level_dir=str(HERE)).countTestCases()
    over = statistics.median(through) - statistics.median(direct)
    return {
        "measured_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "machine": {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
                    "python": platform.python_version(), "mcp": metadata.version("mcp"),
                    "mcp_fleet": metadata.version("mcp-fleet")},
        "startup_to_tool_list": summary(starts),
        "call_run_directly": summary(direct),
        "call_through_the_server": summary(through),
        "overhead_median_ms": round(over * 1000, 1),
        "cancel_to_agent_gone": summary(cancels),
        "lines_of_python": {"before (server.py)": 157, "after": code, "after_total": sum(code.values())},
        "offline_tests": tests,
    }


if __name__ == "__main__":
    results = anyio.run(main)
    out = HERE / "runs" / f"measure-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps(results, indent=2))
    print(f"\nSaved: {out.relative_to(HERE)}")
