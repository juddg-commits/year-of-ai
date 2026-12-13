"""Offline tests for the fleet MCP server: fake agents stand in for real ones, no API calls, free.
Run: .venv/bin/python -m unittest discover tests"""

import asyncio
import contextlib
import io
import json
import math
import os
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from mcp_fleet import registry, runner, server  # noqa: E402

REPO_TOML = Path(__file__).resolve().parents[3] / "fleet.toml"
OK = {"agent": "fake-agent", "status": "ok", "output": "# Brief\nAll cited [S1].", "error": None,
      "cost_usd": 0.42, "seconds": 12.3, "artifacts": {"brief": "/runs/x.md", "trace": "/runs/x.json"}}


def fake_agent(stdout: str = "", stderr: str = "", sleep: float = 0, code: int = 0) -> list:
    """argv for a `python -c` script that behaves like an agent CLI."""
    script = (f"import sys, time\nsys.stderr.write({stderr!r})\nsys.stderr.flush()\ntime.sleep({sleep})\n"
              f"sys.stdout.write({stdout!r})\nsys.exit({code})")
    return [sys.executable, "-c", script]


def run(argv, timeout=30, **kw):
    return asyncio.run(runner.run(argv, tempfile.gettempdir(), timeout, name="fake-agent", **kw))


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:   # a zombie still answers kill(0); ps knows better
        return "Z" in os.popen(f"ps -o stat= -p {pid}").read()
    except OSError:
        return False


def wait_gone(pid: int, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if gone(pid):
            return True
        time.sleep(0.05)
    return gone(pid)


def fleet_with(tool_toml: str, folder: Path) -> registry.Fleet:
    path = folder / "fleet.toml"
    path.write_text(textwrap.dedent(tool_toml))
    return registry.load(path)


class RunAgent(unittest.TestCase):
    def test_result_is_the_last_stdout_line_and_progress_is_ignored(self):
        result = run(fake_agent(stdout="noise\n" + json.dumps(OK) + "\n", stderr="[1/6] Planning…\n[2/6] Researching…\n"))
        self.assertEqual(result, OK)

    def test_agent_error_becomes_a_tool_error_with_what_it_spent(self):
        failed = {**OK, "status": "error", "error": "Stopped: no evidence", "cost_usd": 0.7, "output": None}
        with self.assertRaisesRegex(runner.RunError, r"Stopped: no evidence \(spent \$0\.70\)"):
            run(fake_agent(stdout=json.dumps(failed), code=1))

    def test_crash_without_a_result_reports_the_last_output(self):
        with self.assertRaisesRegex(runner.RunError, "without a result(.|\n)*spent is unknown(.|\n)*Traceback: boom"):
            run(fake_agent(stderr="[1/6] Planning…\nTraceback: boom\n", code=1))

    def test_a_pretty_printed_result_is_still_the_result(self):
        # An agent that prints its result with indent=2 has finished (and maybe paid): the last line alone is "}".
        self.assertEqual(run(fake_agent(stdout=json.dumps(OK, indent=2) + "\n", stderr="[1/1] Done\n")), OK)
        failed = {**OK, "status": "error", "error": "Stopped", "cost_usd": 0.3}
        with self.assertRaisesRegex(runner.RunError, r"Stopped \(spent \$0\.30\)"):
            run(fake_agent(stdout=json.dumps(failed, indent=2), code=1))

    def test_a_result_that_isnt_an_object_is_no_result(self):
        for stdout in ['[1, 2]', '"ok"', '{"status": "ok"', '']:
            with self.subTest(stdout=stdout), self.assertRaisesRegex(runner.RunError, "without a result"):
                run(fake_agent(stdout=stdout))

    def test_a_stuck_agent_is_stopped_at_the_timeout(self):
        start = time.time()
        with self.assertRaisesRegex(runner.RunError, "ran past 0.5s and was stopped"):
            run(fake_agent(stdout=json.dumps(OK), sleep=30), timeout=0.5, grace=1)
        self.assertLess(time.time() - start, 5)       # killed, not waited out
        self.assertEqual(runner.running, {})

    def test_a_failed_run_names_its_trace(self):
        failed = {**OK, "status": "error", "error": "Not fixed (the model finished).", "cost_usd": 0.08, "output": None}
        with self.assertRaisesRegex(runner.RunError, r"Not fixed \(the model finished\)\. \(spent \$0\.08\)\ntrace: /runs/x\.json"):
            run(fake_agent(stdout=json.dumps(failed), code=1))

    def test_an_odd_cost_is_reported_as_unknown_not_a_crash(self):
        for cost in ["lots", None, -1, "nan", [1]]:
            failed = {**OK, "status": "error", "error": "Stopped", "cost_usd": cost, "artifacts": "not a dict"}
            with self.subTest(cost=cost), self.assertRaisesRegex(runner.RunError, r"^Stopped \(spent unknown\)$"):
                run(fake_agent(stdout=json.dumps(failed), code=1))

    def test_a_stderr_line_past_the_stream_limit_does_not_end_the_run(self):
        # The script builds the long line itself: Linux caps one argv string at 128 KB, so passing it in
        # failed to start on CI ("Argument list too long") before the reader was ever tested.
        script = (f"import sys\nsys.stderr.write('x' * 300_000 + '\\n[2/3] still going\\n')\nsys.stderr.flush()\n"
                  f"sys.stdout.write({json.dumps(OK)!r})")
        self.assertEqual(run([sys.executable, "-c", script]), OK)

    def test_progress_lines_are_relayed_and_a_failing_relay_never_stops_the_run(self):
        seen = []

        async def progress(done, total, message):
            seen.append((done, total, message))
            raise RuntimeError("the client went away")

        result = run(fake_agent(stdout=json.dumps(OK), stderr="[1/3] Planning\nnot a stage\n[2/3] Searching\n"),
                     progress=progress)
        self.assertEqual(result, OK)
        self.assertEqual(seen, [(0, 3, "[1/3] Planning"), (1, 3, "[2/3] Searching")])

    def test_a_child_left_holding_the_pipes_doesnt_lose_the_result(self):
        # The agent prints its result and exits, but a child it started keeps stdout open.
        with tempfile.TemporaryDirectory() as d:
            pid_file = Path(d) / "child"
            script = textwrap.dedent(f"""
                import json, subprocess, sys
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
                open({str(pid_file)!r}, "w").write(str(child.pid))
                print(json.dumps({OK!r}), flush=True)
            """)
            start = time.monotonic()
            self.assertEqual(run([sys.executable, "-c", script], timeout=30), OK)
            self.assertLess(time.monotonic() - start, runner.DRAIN_SECONDS + 3)
            self.assertTrue(wait_gone(int(pid_file.read_text())), "the child it left is still running")

    def test_the_agent_gets_no_stdin(self):
        # The server's stdin is the MCP protocol: an agent that reads it would steal the client's messages.
        script = "import sys, json\ndata = sys.stdin.read()\nprint(json.dumps({'status': 'ok', 'output': repr(data)}))"
        self.assertEqual(run([sys.executable, "-c", script])["output"], "''")

    def test_a_program_that_cannot_start_is_a_run_error(self):
        with self.assertRaisesRegex(runner.RunError, "couldn't start"):
            run(["/nonexistent/agent", "--json"])


class Stopping(unittest.TestCase):
    """A cancelled or stuck call stops its agent: the whole process group, after a chance to clean up."""

    def agent(self, folder: Path, handles_interrupt: bool = True) -> list:
        # Writes its pid and a grandchild's pid, then sleeps. On an interrupt, its `finally` leaves a file,
        # as the code fixer's removes its container.
        script = textwrap.dedent(f"""
            import os, signal, subprocess, sys, time
            from pathlib import Path
            folder = Path({str(folder)!r})
            if not {handles_interrupt}:
                signal.signal(signal.SIGINT, signal.SIG_IGN)
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            (folder / "pids").write_text(f"{{os.getpid()}} {{child.pid}}")
            try:
                time.sleep(60)
            finally:
                (folder / "cleaned-up").write_text("yes")
        """)
        return [sys.executable, "-c", script]

    def pids(self, folder: Path) -> list:
        deadline = time.monotonic() + 10
        while not (folder / "pids").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return [int(p) for p in (folder / "pids").read_text().split()]

    def test_a_cancelled_call_kills_the_agent_and_what_it_started(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)

            async def main():
                task = asyncio.create_task(runner.run(self.agent(folder), d, 60, name="fake", grace=5))
                while not (folder / "pids").exists():
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.2)    # let it reach its try block
                started = time.monotonic()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                return time.monotonic() - started

            seconds = asyncio.run(main())
            agent, grandchild = self.pids(folder)
            self.assertTrue(wait_gone(agent), "the agent is still running")
            self.assertTrue(wait_gone(grandchild), "the agent's own child is still running")
            self.assertEqual((folder / "cleaned-up").read_text(), "yes")   # the interrupt let its finally run
            self.assertLess(seconds, 3)
            self.assertEqual(runner.running, {})

    def test_an_agent_that_ignores_the_interrupt_is_killed_after_the_grace(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            start = time.monotonic()
            with self.assertRaisesRegex(runner.RunError, "ran past"):
                asyncio.run(runner.run(self.agent(folder, handles_interrupt=False), d, 1, name="fake", grace=0.5))
            self.assertLess(time.monotonic() - start, 6)
            agent, grandchild = self.pids(folder)
            self.assertTrue(wait_gone(agent) and wait_gone(grandchild))
            self.assertFalse((folder / "cleaned-up").exists())

    def test_stop_all_kills_every_running_agent(self):
        # What the server does on SIGTERM, SIGHUP and at exit.
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)

            async def main():
                task = asyncio.create_task(runner.run(self.agent(folder), d, 60, name="fake"))
                while not (folder / "pids").exists():
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.2)
                runner.stop_all(grace=2)
                with self.assertRaises(runner.RunError):   # it exited without a result
                    await task

            asyncio.run(main())
            agent, grandchild = self.pids(folder)
            self.assertTrue(wait_gone(agent) and wait_gone(grandchild))
            self.assertTrue((folder / "cleaned-up").exists())


TOOLS = """\
[fleet]
max_output_chars = 1000
stop_grace_seconds = 1

[tools.echo]
description = "Echo its argv back as the output."
command = [{python!r}, "-c", "import json, sys; print(json.dumps({{'agent': 'echo', 'status': 'ok', 'output': json.dumps(sys.argv[1:])}}))"]
timeout_seconds = 30

[tools.echo.args.text]
type = "string"
positional = true

[tools.echo.args.folder]
type = "path"
positional = true

[tools.echo.args.count]
type = "int"
flag = "--count"
default = 2
min = 1
max = 3

[tools.echo.args.ratio]
type = "float"
flag = "--ratio"
default = 0.5
max = 1

[tools.echo.args.loud]
type = "bool"
flag = "--loud"
default = false

[tools.missing]
description = "Not installed yet."
command = ["venv/bin/agent", "--json"]
timeout_seconds = 30
"""


class FromTheToml(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        self.fleet = fleet_with(TOOLS.format(python=sys.executable), self.dir)
        self.mcp = server.build(self.fleet)

    def call(self, name, **args) -> str:
        result = asyncio.run(self.mcp.call_tool(name, args))
        text = result.content[0].text
        if result.is_error:
            raise ToolError(text)
        return text

    def echoed(self, **args) -> list:
        text = self.call("echo", **{"text": "hi", "folder": str(self.dir), **args})
        return json.loads(text.split("\n\n", 1)[1])

    def test_argv_is_built_as_listed_flags_then_positionals(self):
        self.assertEqual(self.echoed(), ["--count", "2", "--ratio", "0.5", "hi", str(self.dir)])
        self.assertEqual(self.echoed(count=3, ratio=0.25, loud=True, text="two words"),
                         ["--count", "3", "--ratio", "0.25", "--loud", "two words", str(self.dir)])

    def test_a_number_above_its_max_is_moved_down_and_one_below_its_min_is_refused(self):
        for asked, sent in [(99, "3"), (1, "1"), (2, "2"), (2.0, "2")]:
            with self.subTest(count=asked):
                self.assertEqual(self.echoed(count=asked)[1], sent)
        for asked in [0, -5]:
            with self.subTest(count=asked), self.assertRaisesRegex(ToolError, f"count is {asked}, below its minimum of 1"):
                self.echoed(count=asked)
        for asked, sent in [(5, "1.0"), (-3, "-3.0"), (0.001, "0.001")]:   # ratio has a max and no min
            with self.subTest(ratio=asked):
                self.assertEqual(self.echoed(ratio=asked)[3], sent)

    def test_what_cannot_be_passed_safely_is_refused(self):
        refusals = [
            (dict(count=2.5), "count"), (dict(count="many"), "count"),
            (dict(ratio=math.nan), "finite"), (dict(ratio=math.inf), "finite"), (dict(ratio="x"), "ratio"),
            (dict(loud="sure"), "loud"),
            (dict(text="--count=99"), "can't start with '-'"), (dict(text="-h"), "can't start with '-'"),
            (dict(text="a\x00b"), "NUL"),
            (dict(folder="relative/dir"), "absolute"), (dict(folder=str(self.dir / "nope")), "not a directory"),
            (dict(text=None), "text"),
        ]
        for args, message in refusals:
            with self.subTest(args=args), self.assertRaisesRegex(ToolError, message):
                self.echoed(**args)

    def test_a_path_is_passed_resolved(self):
        (self.dir / "sub").mkdir()
        self.assertEqual(self.echoed(folder=str(self.dir / "sub" / ".."))[-1], str(self.dir))

    def test_the_client_sees_exactly_the_tomls_arguments(self):
        tools = {t.name: t for t in asyncio.run(self.mcp.list_tools())}
        self.assertEqual(set(tools), {"echo", "missing"})
        schema = tools["echo"].input_schema
        self.assertEqual(list(schema["properties"]), ["text", "folder", "count", "ratio", "loud"])
        self.assertEqual(sorted(schema["required"]), ["folder", "text"])
        self.assertEqual(schema["properties"]["count"]["default"], 2)
        self.assertEqual(schema["properties"]["count"]["type"], "integer")
        self.assertIn("From 1 to 3. A value above 3 is moved down to 3. A value below 1 is refused.",
                      schema["properties"]["count"]["description"])
        self.assertNotIn("maximum", schema["properties"]["count"])   # a cap is clamped, never refused
        self.assertEqual(tools["echo"].description, "Echo its argv back as the output.")
        self.assertEqual(tools["missing"].input_schema["properties"], {})

    def test_a_tool_that_isnt_installed_says_so_and_runs_nothing(self):
        with self.assertRaisesRegex(ToolError, "missing isn't installed: venv/bin/agent isn't in"):
            self.call("missing")

    def test_long_output_is_cut_and_points_to_the_file(self):
        text = server.as_text({**OK, "output": "x" * 1500}, 1000)
        self.assertIn("[cut at 1,000 characters; the full text is in /runs/x.md]", text)
        self.assertLess(len(text), 1300)
        patch = server.as_text({**OK, "output": "x" * 1500, "artifacts": {"trace": "/t.json", "patch": "/p.patch"}}, 1000)
        self.assertIn("the full text is in /p.patch", patch)

    def test_a_malformed_result_still_reads_as_text(self):
        text = server.as_text({"status": "ok", "output": {"a": 1}, "cost_usd": "?", "seconds": "slow",
                               "artifacts": ["x"]}, 1000)
        self.assertEqual(text, "? · unknown · ?s\n\n{'a': 1}")


class PathContainment(unittest.TestCase):
    """A path argument can't name a folder of secrets (~/.ssh, ~/.aws...), the home folder that holds
    them, or a folder outside its `within`. Against a fake home folder, so it's the same on any machine."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        for rel in [".ssh", ".aws", ".config/gh", ".docker", "code/repo/src", "elsewhere"]:
            (self.home / rel).mkdir(parents=True)
        (self.home / ".aws" / "credentials").write_text("not-a-real-key")
        (self.home / ".zshrc").write_text("")
        (self.home / "code" / "keys").symlink_to(self.home / ".ssh")
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tool(self, fleet_settings: str = "", within: str = "") -> registry.Fleet:
        return fleet_with(f"""
            [fleet]
            {fleet_settings}
            [tools.echo]
            description = "Echo its argv."
            command = [{sys.executable!r}, "-c", "import json, sys; print(json.dumps({{'status': 'ok', 'output': sys.argv[-1]}}))"]
            timeout_seconds = 30
            [tools.echo.args.repo]
            type = "path"
            positional = true
            {within}
        """, self.root)

    def call(self, fleet: registry.Fleet, path) -> str:
        started = []
        real_run = runner.run

        async def spy(argv, *a, **kw):
            started.append(argv)
            return await real_run(argv, *a, **kw)

        with mock.patch.object(runner, "run", spy):
            result = asyncio.run(server.build(fleet).call_tool("echo", {"repo": str(path)}))
        text = result.content[0].text
        if result.is_error:
            self.assertEqual(started, [], "an agent started for a refused path")
            raise ToolError(text)
        return text.split("\n\n", 1)[1]

    def test_a_projects_folder_under_home_is_fine(self):
        fleet = self.tool()
        self.assertEqual(self.call(fleet, self.home / "code" / "repo"), str(self.home / "code" / "repo"))
        self.assertEqual(self.call(fleet, self.home / "code" / "repo" / "src"), str(self.home / "code" / "repo" / "src"))

    def test_secret_folders_and_what_holds_them_are_refused(self):
        fleet = self.tool()
        for path, message in [(self.home / ".aws", "home/.aws may hold secrets"), (self.home / ".ssh", "may hold secrets"),
                              (self.home / ".config" / "gh", "is inside .*/home/.config"),
                              (self.home / ".docker", "may hold"), (self.home / "code" / "keys", "home/.ssh may hold"),
                              (self.home, "holds .*/home/\\."), (self.root, "holds"), (Path("/"), "holds"),
                              ("~/.aws", "may hold secrets, so the server refuses it .deny_paths entry '~/.\\*'")]:
            with self.subTest(path=path), self.assertRaisesRegex(ToolError, f"repo: .*{message}"):
                self.call(fleet, path)

    def test_deny_paths_can_be_changed_or_turned_off(self):
        fleet = self.tool('deny_paths = ["~/elsewhere"]')
        self.assertEqual(self.call(fleet, self.home / ".aws"), str(self.home / ".aws"))
        with self.assertRaisesRegex(ToolError, "home/elsewhere may hold secrets"):
            self.call(fleet, self.home / "elsewhere")
        self.assertEqual(self.call(self.tool("deny_paths = []"), self.home), str(self.home))

    def test_within_keeps_a_path_inside_its_folders(self):
        fleet = self.tool(within=f'within = {str(self.home / "code")!r}')
        self.assertEqual(self.call(fleet, self.home / "code" / "repo"), str(self.home / "code" / "repo"))
        with self.assertRaisesRegex(ToolError, "is outside .*/home/code, the only folders this tool takes"):
            self.call(fleet, self.home / "elsewhere")
        tools = {t.name: t for t in asyncio.run(server.build(fleet).list_tools())}
        self.assertIn(f"inside {self.home / 'code'}.", tools["echo"].input_schema["properties"]["repo"]["description"])


class Startup(unittest.TestCase):
    def test_without_posix_it_stops_at_startup_and_says_why(self):
        err = io.StringIO()
        with mock.patch.object(server.os, "name", "nt"), mock.patch.object(registry, "load") as load, \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()) as out:
            code = server.main(["--config", str(REPO_TOML), "--check"])
        self.assertEqual(code, 2)
        self.assertIn("needs macOS or Linux", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        load.assert_not_called()


@unittest.skipUnless(REPO_TOML.exists(), "the repo's fleet.toml isn't here (run from the sdist)")
class TheRepoFleet(unittest.TestCase):
    """The repo's own fleet.toml, with a fake runner: the three tools Mother had, plus run_in_sandbox."""

    def setUp(self):
        self.fleet = registry.load(REPO_TOML)
        self.mcp = server.build(self.fleet)

    def call(self, name, **args):
        seen = {}
        self.started = []

        async def fake_run(argv, cwd, timeout, **kw):
            self.started.append(argv)
            seen.update(argv=argv, cwd=cwd, timeout=timeout, **kw)
            return {**OK, "agent": name, "artifacts": {"trace": "/runs/f.json", "patch": "/runs/f.patch"}}

        with mock.patch.object(runner, "run", fake_run), \
                mock.patch.object(registry.Tool, "executable", lambda tool: "PROGRAM"):
            result = asyncio.run(self.mcp.call_tool(name, args))
        if result.is_error:
            raise ToolError(result.content[0].text)
        return seen, result.content[0].text

    def test_the_client_never_sees_the_context_parameter(self):
        tools = {t.name: t for t in asyncio.run(self.mcp.list_tools())}
        self.assertEqual(set(tools), {"research", "recent_research", "fix_code", "run_in_sandbox"})
        self.assertEqual(set(tools["research"].input_schema["properties"]), {"question", "sub_questions", "searches"})
        self.assertEqual(set(tools["fix_code"].input_schema["properties"]), {"repo_path", "test_command", "max_usd"})
        self.assertEqual(tools["fix_code"].input_schema["required"], ["repo_path"])
        self.assertEqual(set(tools["recent_research"].input_schema["properties"]), {"limit"})
        self.assertEqual(set(tools["run_in_sandbox"].input_schema["properties"]), {"repo_path", "command", "timeout_seconds"})
        self.assertIn("$1.25", tools["research"].description)   # the costs, in the TOML author's words

    def test_research_enforces_the_cost_ceiling(self):
        seen, text = self.call("research", question="Why?", sub_questions=10, searches=99)
        self.assertEqual(seen["argv"], ["PROGRAM", "research.py", "--json", "--sub-questions", "4", "--searches", "3", "Why?"])
        self.assertEqual(seen["cwd"], REPO_TOML.parent / "apps" / "research-agent")
        self.assertEqual(seen["timeout"], 900)
        self.assertEqual(seen["grace"], 5)
        self.assertTrue(text.startswith("research · $0.42 · 12s\ntrace: /runs/f.json\npatch: /runs/f.patch\n\n# Brief"))

    def test_recent_research_is_the_research_agents_flag(self):
        seen, _ = self.call("recent_research")
        self.assertEqual(seen["argv"], ["PROGRAM", "research.py", "--json", "--recent", "10"])
        seen, _ = self.call("recent_research", limit=1000)
        self.assertEqual(seen["argv"][-1], "100")

    def test_fix_code_enforces_the_dollar_ceiling(self):
        with tempfile.TemporaryDirectory() as d:
            for asked, sent in [(5, "0.5"), (0.5, "0.5"), (0.2, "0.2"), (0.01, "0.01")]:
                seen, _ = self.call("fix_code", repo_path=d, max_usd=asked)
                self.assertEqual(seen["argv"][seen["argv"].index("--max-usd") + 1], sent, f"asked for {asked}")
            # A caller asking for $0 (or less, or a fraction of a cent) gets no paid run: refused, nothing started
            for asked in [0, -1, 0.001, 0.0099]:
                with self.subTest(max_usd=asked), self.assertRaisesRegex(ToolError, "below its minimum of 0.01; nothing ran"):
                    seen, _ = self.call("fix_code", repo_path=d, max_usd=asked)
                self.assertEqual(self.started, [], f"an agent started for max_usd={asked}")
            seen, text = self.call("fix_code", repo_path=d)
        self.assertEqual(seen["timeout"], 1200)
        self.assertEqual(seen["argv"], ["PROGRAM", "fix.py", "--json", "--test", "python -m pytest -q", "--max-usd", "0.5",
                                        str(Path(d).resolve())])
        self.assertTrue(text.startswith("fix_code · $0.42 · 12s\ntrace: /runs/f.json\npatch: /runs/f.patch\n\n"))

    def test_fix_code_passes_the_test_command_as_one_argument(self):
        with tempfile.TemporaryDirectory() as d:
            seen, _ = self.call("fix_code", repo_path=d, test_command="python -m pytest -q tests/unit; rm -rf /")
        self.assertIn("python -m pytest -q tests/unit; rm -rf /", seen["argv"])   # fix.py splits it; no shell runs it

    def test_fix_code_refuses_bad_input_before_running_anything(self):
        with tempfile.TemporaryDirectory() as d:
            for bad in [float("nan"), float("inf"), "lots"]:
                with self.assertRaisesRegex(ToolError, "max_usd"):
                    self.call("fix_code", repo_path=d, max_usd=bad)
            with self.assertRaisesRegex(ToolError, "not a directory"):
                self.call("fix_code", repo_path=str(Path(d) / "missing"))
        with self.assertRaisesRegex(ToolError, "absolute"):
            self.call("fix_code", repo_path="relative/repo")

    def test_run_in_sandbox_caps_its_timeout(self):
        with tempfile.TemporaryDirectory() as d:
            seen, _ = self.call("run_in_sandbox", repo_path=d, command="python -m pytest -q -x", timeout_seconds=9999)
        self.assertEqual(seen["argv"], ["PROGRAM", "sandbox.py", "--json", "--command", "python -m pytest -q -x",
                                        "--timeout", "300", str(Path(d).resolve())])
        self.assertEqual(seen["timeout"], 420)


class ThroughAClient(unittest.TestCase):
    """An MCP client session in this process: progress notifications reach the caller, errors come back as errors."""

    def test_progress_and_errors_reach_the_client(self):
        from mcp import Client
        with tempfile.TemporaryDirectory() as d:
            agent = Path(d) / "agent.py"
            agent.write_text(textwrap.dedent("""
                import json, sys
                print("[1/2] Planning", file=sys.stderr, flush=True)
                print("[2/2] Writing", file=sys.stderr, flush=True)
                fail = "--fail" in sys.argv
                print(json.dumps({"agent": "a", "status": "error" if fail else "ok", "error": "Stopped" if fail else None,
                                  "output": "done", "cost_usd": 0.1, "seconds": 1, "artifacts": {"trace": "/t.json"}}))
            """))
            fleet = fleet_with(f"""
                [tools.agent]
                description = "A fake agent."
                command = [{sys.executable!r}, "agent.py"]
                timeout_seconds = 30
                [tools.agent.args.fail]
                type = "bool"
                flag = "--fail"
                default = false
            """, Path(d))
            seen = []

            async def progress(done, total, message):
                seen.append((done, total, message))

            async def main():
                async with Client(server.build(fleet)) as client:
                    ok = await client.call_tool("agent", {}, progress_callback=progress)
                    failed = await client.call_tool("agent", {"fail": True})
                return ok, failed

            ok, failed = asyncio.run(main())
        self.assertFalse(ok.is_error)
        self.assertTrue(ok.content[0].text.endswith("\n\ndone"))
        self.assertEqual(seen, [(0, 2, "[1/2] Planning"), (1, 2, "[2/2] Writing")])
        self.assertTrue(failed.is_error)
        self.assertIn("Stopped (spent $0.10)\ntrace: /t.json", failed.content[0].text)


if __name__ == "__main__":
    unittest.main()
