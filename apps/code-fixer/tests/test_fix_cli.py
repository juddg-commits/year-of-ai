"""fix.py's own checks on --max-usd, before anything runs. Offline and free: it stops before any API call."""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import fix   # the CLI at the app root

from code_fixer import agent, config


class MaxUsd(unittest.TestCase):
    def run_fix(self, *argv) -> tuple:
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["fix.py", "/nonexistent/repo", "--json", *argv]), \
                mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "not-a-real-key"}), \
                mock.patch.object(fix.llm, "load_dotenv"), mock.patch.object(fix.sandbox, "docker_bin", return_value="docker"), \
                mock.patch.object(fix.sandbox, "image_id", return_value="sha256:fake"), \
                mock.patch.object(agent, "fix", side_effect=ValueError("stopped here by the test")) as started, \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = fix.main()
        return code, json.loads(out.getvalue()), started

    def test_a_person_can_ask_for_up_to_five_dollars(self):
        self.assertEqual((config.MAX_USD, config.MAX_USD_CLI), (0.50, 5.00))
        for asked in ["0.01", "0.5", "5"]:
            with self.subTest(max_usd=asked):
                _, result, started = self.run_fix("--max-usd", asked)
                self.assertEqual(started.call_args.kwargs["limits"].max_usd, float(asked))
                self.assertIn("stopped here by the test", result["error"])

    def test_zero_negative_nan_and_over_five_are_refused_before_anything_runs(self):
        for asked in ["0", "-1", "nan", "5.01"]:
            with self.subTest(max_usd=asked):
                code, result, started = self.run_fix(f"--max-usd={asked}")
                self.assertEqual((code, result["status"]), (1, "error"))
                self.assertIn("--max-usd must be above 0 and at most 5", result["error"])
                started.assert_not_called()


if __name__ == "__main__":
    unittest.main()
