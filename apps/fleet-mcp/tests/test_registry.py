"""fleet.toml: what loads, and every bad shape refused with the line that's wrong. Offline and free.
Run: .venv/bin/python -m unittest discover tests"""

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from mcp_fleet import registry  # noqa: E402
from mcp_fleet.registry import ConfigError  # noqa: E402

GOOD = """\
# a comment
[fleet]
max_output_chars = 30000

[tools.research]
description = \"\"\"Research a question.
Costs real money.\"\"\"
cwd = "agent"
command = ["bin/agent", "--json"]
timeout_seconds = 900

[tools.research.args.question]
type = "string"
positional = true

[tools.research.args.sub_questions]
type = "int"
flag = "--sub-questions"
default = 4
min = 1
max = 4

[tools.research.args.max_usd]
type = "float"
description = "Dollar ceiling."
flag = "--max-usd"
default = 0.5
min = 0.01
max = 0.5

[tools.research.args.verbose]
type = "bool"
flag = "--verbose"
default = false
"""


class Load(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        (self.dir / "agent" / "bin").mkdir(parents=True)

    def write(self, text: str) -> Path:
        path = self.dir / "fleet.toml"
        path.write_text(textwrap.dedent(text))
        return path

    def refused(self, text: str, message: str, line: int | None):
        with self.assertRaises(ConfigError) as caught:
            registry.load(self.write(text))
        error = str(caught.exception)
        self.assertIn(message, error)
        if line is not None:
            self.assertIn(f"fleet.toml:{line}:", error, error)
        return error

    def test_a_good_file_loads_in_the_order_written(self):
        fleet = registry.load(self.write(GOOD))
        self.assertEqual(fleet.max_output_chars, 30000)
        self.assertEqual(fleet.stop_grace, registry.DEFAULT_STOP_GRACE)
        tool = fleet.tools["research"]
        self.assertEqual(tool.cwd, (self.dir / "agent").resolve())
        self.assertEqual(tool.command, ("bin/agent", "--json"))
        self.assertEqual(tool.timeout, 900.0)
        self.assertEqual(tool.description, "Research a question.\nCosts real money.")
        self.assertEqual([a.name for a in tool.args], ["question", "sub_questions", "max_usd", "verbose"])
        question, subs, usd, verbose = tool.args
        self.assertTrue(question.required and question.positional)
        self.assertEqual((subs.flag, subs.default, subs.min, subs.max), ("--sub-questions", 4, 1, 4))
        self.assertEqual((usd.default, usd.description), (0.5, "Dollar ceiling."))
        self.assertIs(verbose.default, False)

    def test_a_missing_program_is_reported_not_refused(self):
        fleet = registry.load(self.write(GOOD))   # agent/bin/agent doesn't exist yet: a fresh checkout
        self.assertEqual([t.name for t in registry.missing(fleet)], ["research"])
        self.assertIn("NOT INSTALLED", registry.describe(fleet))
        program = self.dir / "agent" / "bin" / "agent"
        program.write_text("#!/bin/sh\n")
        program.chmod(0o755)
        self.assertEqual(registry.missing(fleet), [])
        self.assertEqual(fleet.tools["research"].executable(), str(program))
        self.assertIn("sub_questions: int, --sub-questions, default 4, 1 to 4", registry.describe(fleet))

    def test_a_bare_command_is_looked_up_on_path(self):
        fleet = registry.load(self.write(GOOD.replace('["bin/agent", "--json"]', '["sh", "-c", "true"]')))
        self.assertTrue(fleet.tools["research"].executable().endswith("/sh"))

    def test_syntax_errors_name_the_line(self):
        self.refused('[tools.x]\ndescription = "unclosed\n', "not valid TOML", None)

    def test_a_missing_file_says_what_to_pass(self):
        with self.assertRaisesRegex(ConfigError, "no such file.*--config"):
            registry.load(self.dir / "nope.toml")

    def test_a_command_string_is_refused(self):
        self.refused(GOOD.replace('["bin/agent", "--json"]', '"bin/agent --json"'), "no shell runs it", 9)

    def test_each_bad_shape_is_refused_with_its_line(self):
        cases = [
            (GOOD.replace("max_output_chars = 30000", "max_output_chars = 30000\ncolour = 1"), "unknown key 'colour'", 4),
            (GOOD.replace('cwd = "agent"', 'cwd = "agent"\nshell = true'), "unknown key 'shell'", 9),
            (GOOD.replace('positional = true', 'positional = true\nchoices = ["a"]'), "unknown key 'choices'", 15),
            (GOOD.replace('command = ["bin/agent", "--json"]\n', ''), "must be a list", 5),
            (GOOD.replace('command = ["bin/agent", "--json"]', 'command = []'), "must be a list", 9),
            (GOOD.replace('timeout_seconds = 900\n', ''), "timeout_seconds is required", 5),
            (GOOD.replace('timeout_seconds = 900', 'timeout_seconds = 0'), "timeout_seconds is required", 10),
            (GOOD.replace('timeout_seconds = 900', 'timeout_seconds = "900"'), "timeout_seconds is required", 10),
            (GOOD.replace('cwd = "agent"', 'cwd = "missing"'), "is not a folder", 8),
            (GOOD.replace('type = "string"\n', ''), "needs a type", 12),
            (GOOD.replace('type = "string"', 'type = "list"'), "needs a type", 13),
            (GOOD.replace('max = 4\n', 'max = 0\n'), "max (0) is below min (1)", 21),
            (GOOD.replace('default = 4\n', 'default = 9\n'), "outside min..max", 19),
            (GOOD.replace('default = 4\n', 'default = "4"\n'), "default must be an int", 19),
            (GOOD.replace('min = 1\n', 'min = 1.5\n'), "must be a whole number", 20),
            (GOOD.replace('default = 0.5\n', 'default = nan\n'), "default must be a float", 27),
            (GOOD.replace('max = 0.5\n', 'max = inf\n'), "must be a number", 29),
            (GOOD.replace('positional = true', 'positional = true\nflag = "--q"'), "exactly one of", 12),
            (GOOD.replace('positional = true\n', ''), "exactly one of", 12),
            (GOOD.replace('flag = "--max-usd"', 'flag = "--sub-questions"'), "two arguments use the flag", 26),
            (GOOD.replace('flag = "--max-usd"', 'flag = "max usd"'), "must look like --name", 26),
            (GOOD.replace('flag = "--verbose"', 'positional = true'), "a bool can't be positional", 33),
            (GOOD.replace('[tools.research.args.verbose]', '[tools.research.args.class]'), "argument name 'class'", 31),
            (GOOD.replace('[tools.research.args.verbose]', '[tools.research.args._x]'), "argument name '_x'", 31),
            (GOOD.replace('[tools.research.args.verbose]', '[tools.research.args.ctx]'), "argument name 'ctx' is the server's", 31),
            (GOOD.replace('[tools.research.args.verbose]\ntype = "bool"', '[tools.research.args.verbose]\ntype = "bool"\nmin = 0'), "only int and float", 33),
            (GOOD.replace('[tools.research]', '[tools."bad name"]').replace("tools.research.", 'tools."bad name".'), "tool name 'bad name'", 5),
            (GOOD.replace('description = """Research a question.\nCosts real money."""\n', ''), "needs a description", 5),
            ("[fleet]\nmax_output_chars = 30000\n", "no tools", None),
        ]
        for text, message, line in cases:
            with self.subTest(message=message):
                self.refused(text, message, line)

    def test_a_path_cannot_have_a_default(self):
        text = GOOD + '\n[tools.research.args.repo]\ntype = "path"\nflag = "--repo"\ndefault = "/tmp"\n'
        self.refused(text, "a path can't have a default", 39)

    def test_stop_grace_has_a_range(self):
        self.refused(GOOD.replace("max_output_chars = 30000", "stop_grace_seconds = 120"), "stop_grace_seconds", 3)
        fleet = registry.load(self.write(GOOD.replace("max_output_chars = 30000", "stop_grace_seconds = 0")))
        self.assertEqual(fleet.stop_grace, 0.0)

    def test_deny_paths_defaults_to_the_home_folders_hidden_entries(self):
        self.assertEqual(registry.load(self.write(GOOD)).deny_paths, ("~/.*",))
        fleet = registry.load(self.write(GOOD.replace("max_output_chars = 30000", 'deny_paths = ["/srv/keys", "private", "~/x"]')))
        self.assertEqual(fleet.deny_paths, ("/srv/keys", str(self.dir / "private"), "~/x"))   # relative to the file
        self.assertEqual(registry.load(self.write(GOOD.replace("max_output_chars = 30000", "deny_paths = []"))).deny_paths, ())
        for bad in ['"~/.*"', '[1]', '[""]']:
            with self.subTest(deny_paths=bad):
                self.refused(GOOD.replace("max_output_chars = 30000", f"deny_paths = {bad}"), "deny_paths must be a list", 3)

    def test_within_is_a_paths_folders(self):
        (self.dir / "repos").mkdir()
        repo = '\n[tools.research.args.repo]\ntype = "path"\nflag = "--repo"\n'
        fleet = registry.load(self.write(GOOD + repo + 'within = "repos"\n'))
        self.assertEqual(fleet.tools["research"].args[-1].within, (self.dir / "repos",))
        fleet = registry.load(self.write(GOOD + repo + f'within = ["repos", {str(self.dir)!r}]\n'))
        self.assertEqual(fleet.tools["research"].args[-1].within, (self.dir / "repos", self.dir))
        self.assertIn(f"inside {self.dir / 'repos'} or {self.dir}", registry.describe(fleet))
        self.refused(GOOD + repo + 'within = "missing"\n', "within: ", 39)
        self.refused(GOOD + repo + 'within = 3\n', "within must be a folder", 39)
        self.refused(GOOD.replace('positional = true', 'positional = true\nwithin = "repos"'), "only a path argument", 15)


class TheRepoFile(unittest.TestCase):
    def test_the_repos_fleet_toml_loads(self):
        path = Path(__file__).resolve().parents[3] / "fleet.toml"
        if not path.exists():
            self.skipTest("no fleet.toml at the repo root yet")
        fleet = registry.load(path)
        self.assertEqual(set(fleet.tools), {"research", "recent_research", "fix_code", "run_in_sandbox"})


if __name__ == "__main__":
    unittest.main()
