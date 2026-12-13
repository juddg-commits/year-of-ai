"""The real server process over stdio, with an agent running: however the server is stopped, or the
call cancelled, the agent and what it started are gone, and its own cleanup ran. Offline and free.

The client here is raw JSON-RPC on purpose: the SDK's stdio client kills the server's whole process
tree when it closes, which would hide a server that leaves its agents running. Claude Code is the
real client, and the server can't count on it doing that.
Run: .venv/bin/python -m unittest discover tests"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parent.parent

AGENT = """\
import os, subprocess, sys, time
from pathlib import Path
folder = Path(sys.argv[1])
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
(folder / "pids").write_text(f"{os.getpid()} {child.pid}")
try:
    time.sleep(60)
finally:
    (folder / "cleaned-up").write_text("yes")
"""


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return "Z" not in subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout


class ServerExit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        (self.dir / "agent.py").write_text(AGENT)
        (self.dir / "fleet.toml").write_text(textwrap.dedent(f"""
            [tools.sleepy]
            description = "Sleeps for a minute, like a long paid run."
            command = [{sys.executable!r}, "agent.py", {str(self.dir)!r}]
            timeout_seconds = 120
        """))
        env = {**os.environ, "PYTHONPATH": str(APP)}
        self.server = subprocess.Popen([sys.executable, "-m", "mcp_fleet", "--config", str(self.dir / "fleet.toml")],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for pid in getattr(self, "pids", []):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if self.server.poll() is None:
            self.server.kill()
        self.server.wait()
        for stream in (self.server.stdin, self.server.stdout, self.server.stderr):
            if not stream.closed:
                stream.close()

    def send(self, message: dict):
        self.server.stdin.write((json.dumps(message) + "\n").encode())
        self.server.stdin.flush()

    def start_a_long_call(self):
        import mcp_types
        self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": mcp_types.LATEST_PROTOCOL_VERSION, "capabilities": {},
                              "clientInfo": {"name": "test", "version": "1"}}})
        self.assertIn('"id":1', self.server.stdout.readline().decode())
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "sleepy", "arguments": {}}})
        deadline = time.monotonic() + 15
        while not (self.dir / "pids").exists():
            self.assertLess(time.monotonic(), deadline, "the agent never started")
            time.sleep(0.02)
        time.sleep(0.3)   # past the agent's `try`
        self.pids = [int(p) for p in (self.dir / "pids").read_text().split()]
        self.assertTrue(all(alive(p) for p in self.pids))

    def assert_agent_stopped(self, within: float = 5):
        deadline = time.monotonic() + within
        while any(alive(p) for p in self.pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(alive(self.pids[0]), "the agent is still running")
        self.assertFalse(alive(self.pids[1]), "the agent's own child is still running")
        self.assertTrue((self.dir / "cleaned-up").exists(), "the agent's cleanup didn't run")

    def assert_server_exits(self, codes: tuple):
        try:
            code = self.server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("the server didn't exit")
        self.assertIn(code, codes)

    def test_the_client_closing_stdin_stops_the_agent(self):
        self.start_a_long_call()
        self.server.stdin.close()
        self.assert_server_exits((0,))
        self.assert_agent_stopped()
        self.assertNotIn(b"Traceback", self.server.stderr.read())

    def test_sigterm_stops_the_agent(self):
        self.start_a_long_call()
        self.server.send_signal(signal.SIGTERM)
        self.assert_server_exits((128 + signal.SIGTERM,))
        self.assert_agent_stopped()

    def test_sighup_stops_the_agent(self):
        self.start_a_long_call()
        self.server.send_signal(signal.SIGHUP)
        self.assert_server_exits((128 + signal.SIGHUP,))
        self.assert_agent_stopped()

    def test_sigint_stops_the_agent(self):
        self.start_a_long_call()
        self.server.send_signal(signal.SIGINT)
        self.assert_server_exits((128 + signal.SIGINT,))
        self.assert_agent_stopped()

    def test_a_cancelled_call_stops_the_agent_and_the_server_keeps_serving(self):
        self.start_a_long_call()
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2, "reason": "test"}})
        self.assert_agent_stopped()
        self.send({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        reply = json.loads(self.server.stdout.readline())
        while reply.get("id") != 3:   # a cancelled request may still get its own reply first
            reply = json.loads(self.server.stdout.readline())
        self.assertEqual([t["name"] for t in reply["result"]["tools"]], ["sleepy"])


if __name__ == "__main__":
    unittest.main()
