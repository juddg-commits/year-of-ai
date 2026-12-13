#!/usr/bin/env python3
"""Run a command against a copy of a repo in the code fixer's sandbox. No model, no cost.

    .venv/bin/python sandbox.py path/to/repo
    .venv/bin/python sandbox.py path/to/repo --command "python -m pytest -q tests/unit" --timeout 120

The repo is copied with the fixer's limits (3,000 files, 30 MB; secrets like .env are skipped) and
never modified. The command runs in a fresh container (code_fixer.sandbox.run_tests: no network,
512 MB, one CPU, read-only), split into argv like a shell would split it, but no shell runs it.
The full output and a JSON trace are saved in runs/.

With --json it follows the fleet's result contract (the fleet's run_in_sandbox tool): progress on
stderr, and stdout gets exactly one JSON object: {agent, status, output, error, cost_usd, seconds,
artifacts}. "ok" means the command ran, whatever its exit code; "error" means it couldn't run."""

import argparse
import json
import re
import shlex
import sys
import tempfile
import time
from pathlib import Path

from code_fixer import config, sandbox, workspace

MAX_TIMEOUT = 300   # seconds; the fleet's TOML caps it here too


def contract(status: str, *, output=None, error=None, seconds=0.0, artifacts=None) -> str:
    return json.dumps({"agent": "code-fixer-sandbox", "status": status, "output": output, "error": error,
                       "cost_usd": 0, "seconds": round(seconds, 1), "artifacts": artifacts or {}})


def save(repo: Path, command: list, copied, run, runs_dir: Path) -> dict:
    """The full output (.log) and what happened (.json), in runs/."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", repo.name)[:40] or "repo"
    base = runs_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}-sandbox"
    log, trace = Path(f"{base}.log"), Path(f"{base}.json")
    log.write_text(run.raw)
    trace.write_text(json.dumps({
        "repo": str(repo), "command": command, "image": config.IMAGE,
        "copied_files": len(copied.files), "copied_bytes": copied.bytes, "skipped": copied.skipped,
        "run": {k: v for k, v in run.as_dict().items() if k != "output"}, "output_file": str(log),
    }, indent=2))
    return {"output": str(log), "trace": str(trace)}


def report(command: list, copied, run) -> str:
    lines = [f"{run.summary()} in {run.seconds:.1f}s", f"Command: {shlex.join(run.command)}"]
    if copied.skipped:
        shown = ", ".join(f"{path} ({why})" for path, why in copied.skipped[:10])
        more = f" and {len(copied.skipped) - 10} more" if len(copied.skipped) > 10 else ""
        lines.append(f"Not copied: {shown}{more}")
    return "\n".join(lines) + f"\n\n```text\n{run.output.rstrip()}\n```"


def main(argv: list | None = None, runs_dir: Path | None = None) -> int:
    p = argparse.ArgumentParser(description="Run a command against a copy of a repo in the sandbox.")
    p.add_argument("repo", help="path to the repo (it is copied, never modified)")
    p.add_argument("--command", default=config.DEFAULT_TEST_COMMAND,
                   help=f'what to run (default "{config.DEFAULT_TEST_COMMAND}")')
    p.add_argument("--timeout", type=int, default=config.TEST_TIMEOUT,
                   help=f"seconds before the container is killed, 1 to {MAX_TIMEOUT} (default {config.TEST_TIMEOUT})")
    p.add_argument("--json", action="store_true",
                   help="print one JSON result on stdout, progress on stderr (the fleet's result contract)")
    args = p.parse_args(argv)
    say = (lambda msg="": print(msg, file=sys.stderr)) if args.json else print
    started = time.monotonic()

    def fail(message: str, **extra) -> int:
        print(contract("error", error=message, seconds=time.monotonic() - started, **extra) if args.json else message,
              file=sys.stdout if args.json else sys.stderr)
        return 1

    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir():
        return fail(f"{repo} is not a directory")
    if not 1 <= args.timeout <= MAX_TIMEOUT:
        return fail(f"--timeout must be from 1 to {MAX_TIMEOUT} seconds")
    try:
        command = shlex.split(args.command)
    except ValueError as e:
        return fail(f"Can't parse --command: {e}")
    if not command:
        return fail("--command is empty")
    if not sandbox.docker_bin():
        return fail("Docker isn't available: install and open OrbStack (see README).")
    if not sandbox.image_id():
        return fail(f"The sandbox image isn't built: docker build -t {config.IMAGE} sandbox")

    try:
        with tempfile.TemporaryDirectory(prefix="code-fixer-sandbox-") as tmp:
            say(f"[1/2] Copying {repo}")
            try:
                copied = workspace.copy_repo(repo, Path(tmp) / "repo")
            except (ValueError, OSError) as e:   # too big, unreadable
                return fail(f"Can't copy the repo: {e}")
            say(f"[2/2] Running {shlex.join(command)} on {len(copied.files):,} files (at most {args.timeout}s)")
            run = sandbox.run_tests(Path(tmp) / "repo", command, timeout=args.timeout)
    except KeyboardInterrupt:   # the caller stopped it; run_tests already removed the container
        return fail("Stopped: interrupted")
    paths = save(repo, command, copied, run, Path(runs_dir or config.RUNS_DIR))
    seconds = time.monotonic() - started
    if run.error:
        return fail(f"The sandbox couldn't run it: {run.error}", artifacts=paths)
    text = report(command, copied, run)
    if args.json:
        print(contract("ok", output=text, seconds=seconds, artifacts=paths))
    else:
        print(text + f"\n\nFull output: {paths['output']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
