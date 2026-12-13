"""sandbox.py, the fleet's run_in_sandbox tool, against a fake docker: offline and free.
(test_sandbox.py's Live tests cover the real container when OrbStack and the image are there.)"""

import io
import json
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import sandbox as cli   # the CLI at the app root, not code_fixer.sandbox

from tests.fakes import make_repo

FAKE_DOCKER = """\
#!{python}
# A stand-in for docker: records each call, and for `run` lists what the container would see at /src.
import json, os, sys, time
args = sys.argv[1:]
log = os.environ["FAKE_DOCKER_LOG"]
entry = {{"args": args}}
if args[:1] == ["run"]:
    mount = args[args.index("-v") + 1].rsplit(":/src:ro", 1)[0]
    entry["mount"] = mount
    entry["files"] = sorted(os.listdir(mount))
with open(log, "a") as f:
    f.write(json.dumps(entry) + "\\n")
if args[:2] == ["image", "inspect"]:
    if os.environ.get("FAKE_DOCKER_NO_IMAGE"):
        sys.exit(1)
    print("sha256:fake")
elif args[:1] == ["run"]:
    sys.stdout.write(os.environ.get("FAKE_DOCKER_OUTPUT", ""))
    sys.stdout.flush()
    time.sleep(float(os.environ.get("FAKE_DOCKER_SLEEP", "0")))
    sys.exit(int(os.environ.get("FAKE_DOCKER_EXIT", "0")))
"""

PYTEST_OUTPUT = """\
.F
=========================== short test summary info ============================
PASSED test_calc.py::test_zero
FAILED test_calc.py::test_add - assert -1 == 5
1 failed, 1 passed in 0.02s
"""


class SandboxCli(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = make_repo(self.root / "repo")
        (self.repo / ".env").write_text("ANTHROPIC_API_KEY=not-a-real-key\n")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text(FAKE_DOCKER.format(python=sys.executable))
        docker.chmod(docker.stat().st_mode | stat.S_IEXEC)
        self.log = self.root / "docker-calls.jsonl"
        self.runs = self.root / "runs"
        self.env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "FAKE_DOCKER_LOG": str(self.log),
                    "FAKE_DOCKER_OUTPUT": PYTEST_OUTPUT, "FAKE_DOCKER_EXIT": "1"}

    def run_cli(self, *argv, **env):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, **env}), redirect_stdout(out), redirect_stderr(io.StringIO()), \
                mock.patch("tempfile.tempdir", str(self.root / "tmp")):
            (self.root / "tmp").mkdir(exist_ok=True)
            code = cli.main(["--json", *argv], runs_dir=self.runs)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1, "stdout must carry exactly one JSON object")
        return code, json.loads(lines[0])

    def calls(self) -> list:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_runs_pytest_on_a_copy_and_reports_the_summary(self):
        code, result = self.run_cli(str(self.repo))
        self.assertEqual(code, 0)
        self.assertEqual((result["agent"], result["status"], result["cost_usd"]), ("code-fixer-sandbox", "ok", 0))
        self.assertTrue(result["output"].startswith("1 failed, 1 passed (exit 1) in "))
        self.assertIn("Command: python -m pytest -q -rA", result["output"])
        self.assertIn("Not copied: .env (may hold secrets)", result["output"])
        self.assertIn("FAILED test_calc.py::test_add", result["output"])
        self.assertNotIn("PASSED test_calc.py::test_zero", result["output"])   # a count, as the fixer's model reads it

        run = next(c for c in self.calls() if c["args"][0] == "run")
        for flag in (["--network", "none"], ["--cap-drop", "ALL"], ["--read-only"], ["--pull", "never"]):
            self.assertTrue(any(run["args"][i:i + len(flag)] == flag for i in range(len(run["args"]))), flag)
        self.assertNotEqual(Path(run["mount"]), self.repo)              # a copy, never the repo itself
        self.assertEqual(run["files"], ["calc.py", "test_calc.py"])       # without the .env
        self.assertFalse(Path(run["mount"]).exists())                    # and the copy is gone afterwards
        self.assertEqual(sorted(p.name for p in self.repo.iterdir()), [".env", "calc.py", "test_calc.py"])

        saved = result["artifacts"]
        self.assertEqual(Path(saved["output"]).read_text(), PYTEST_OUTPUT)   # the full output, untrimmed
        trace = json.loads(Path(saved["trace"]).read_text())
        self.assertEqual(trace["run"]["outcomes"], {"test_calc.py::test_zero": "passed", "test_calc.py::test_add": "failed"})
        self.assertEqual(trace["skipped"], [[".env", "may hold secrets"]])
        self.assertNotIn("not-a-real-key", Path(saved["trace"]).read_text() + Path(saved["output"]).read_text())

    def test_any_command_the_image_can_run(self):
        code, result = self.run_cli(str(self.repo), "--command", "python -c 'print(42)'",
                                    FAKE_DOCKER_OUTPUT="42\n", FAKE_DOCKER_EXIT="0")
        self.assertEqual(code, 0)
        self.assertTrue(result["output"].startswith("exit 0 in "))
        run = next(c for c in self.calls() if c["args"][0] == "run")
        self.assertEqual(run["args"][-3:], ["python", "-c", "print(42)"])   # split like a shell, run without one

    def test_a_hung_command_is_stopped_and_its_container_removed(self):
        code, result = self.run_cli(str(self.repo), "--timeout", "1", FAKE_DOCKER_SLEEP="30")
        self.assertEqual(code, 0)
        self.assertTrue(result["output"].startswith("stopped after 1s (hung)"))
        self.assertTrue(any(c["args"][:2] == ["rm", "--force"] for c in self.calls()))

    def test_without_docker_or_the_image_nothing_runs(self):
        with mock.patch.object(cli.sandbox, "docker_bin", return_value=None):
            code, result = self.run_cli(str(self.repo))
        self.assertEqual((code, result["status"]), (1, "error"))
        self.assertIn("install and open OrbStack", result["error"])
        code, result = self.run_cli(str(self.repo), FAKE_DOCKER_NO_IMAGE="1")
        self.assertIn("docker build -t code-fixer-sandbox:1 sandbox", result["error"])
        self.assertFalse([c for c in self.calls() if c["args"][0] == "run"])

    def test_bad_input_is_refused_before_anything_runs(self):
        for argv, message in [
            ([str(self.root / "missing")], "is not a directory"),
            ([str(self.repo), "--timeout", "0"], "--timeout must be from 1 to 300"),
            ([str(self.repo), "--timeout", "301"], "--timeout must be from 1 to 300"),
            ([str(self.repo), "--command", "python -c 'unclosed"], "Can't parse --command"),
            ([str(self.repo), "--command", "  "], "--command is empty"),
        ]:
            with self.subTest(argv=argv):
                code, result = self.run_cli(*argv)
                self.assertEqual((code, result["status"]), (1, "error"))
                self.assertIn(message, result["error"])
        self.assertEqual(self.calls(), [])

    def test_a_repo_over_the_limits_is_refused(self):
        with mock.patch.object(cli.workspace.config, "MAX_REPO_FILES", 1):
            code, result = self.run_cli(str(self.repo))
        self.assertEqual(code, 1)
        self.assertIn("Can't copy the repo", result["error"])
        self.assertFalse([c for c in self.calls() if c["args"][0] == "run"])

    def test_a_folder_of_keys_is_refused_and_nothing_runs(self):
        # run_in_sandbox(repo_path="~/.aws", command="cat credentials") would have returned the key
        aws = self.root / ".aws"
        aws.mkdir()
        (aws / "credentials").write_text("aws_secret_access_key = not-a-real-key\n")
        code, result = self.run_cli(str(aws), "--command", "cat credentials")
        self.assertEqual((code, result["status"]), (1, "error"))
        self.assertIn("may hold secrets", result["error"])
        self.assertFalse([c for c in self.calls() if c["args"][0] == "run"])
        self.assertNotIn("not-a-real-key", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
