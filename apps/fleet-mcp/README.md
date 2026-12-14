# mcp-fleet: every agent, one plug

My agents are standalone apps, each with its own folder, dependencies, tests and ship. This [MCP](https://modelcontextprotocol.io) server exposes all of them as tools, so an orchestrator (my Mother agent in Claude Code, or any MCP client) can call them. It isn't tied to my agents. Any command-line program that follows one small result contract becomes a tool when you add a block to a TOML file, without writing any Python.

**There's no real-world result for the server itself yet.** The offline tests use fake agents, the timings in DESIGN.md come from a fake agent on my Mac, and the costs below come from the agents' own saved runs. Version 0.1.0 builds and installs cleanly in CI, but I haven't released it on PyPI or made a real call through it from Claude Code yet.

## Install

Needs Python 3.11+ on macOS or Linux. It stops agents through POSIX process groups, so on Windows it exits at startup and says so.

```bash
uvx mcp-fleet --config fleet.toml --check     # or: pip install mcp-fleet
```

Then add it to your `.mcp.json`:

```json
{
  "mcpServers": {
    "fleet": {"type": "stdio", "command": "uvx", "args": ["mcp-fleet", "--config", "/absolute/path/to/fleet.toml"]}
  }
}
```

The server key (`fleet` here) and the tool names in the TOML make the names a client sees, like `mcp__fleet__research`.

## The tools in this repo

The repo's [fleet.toml](https://github.com/juddg-commits/year-of-ai/blob/main/fleet.toml) offers four:

| Tool | What it does | Cost |
|---|---|---|
| `research(question, sub_questions=4, searches=3)` | Runs the [research agent](https://github.com/juddg-commits/year-of-ai/tree/main/apps/research-agent): a brief where every sentence cites its source | $1.25 and 2.5 min at 4 × 3 on the tuned run (runs/20260928-092603, before quote recovery); $0.37 and 7.5 min at 2 × 1 on the shipped code (runs/20260928-102158) |
| `recent_research(limit=10)` | Lists past briefs and their files, so a caller can reuse one instead of paying again | free |
| `fix_code(repo_path, test_command="python -m pytest -q", max_usd=0.50)` | Runs the [code fixer](https://github.com/juddg-commits/year-of-ai/tree/main/apps/code-fixer): a Python repo with failing tests in, a patch checked in a fresh sandbox out. It never edits the repo | ~$0.08 a fix on the held-out set; capped at $0.50 |
| `run_in_sandbox(repo_path, command="python -m pytest -q", timeout_seconds=60)` | Runs one command against a copy of a repo in the code fixer's locked-down container and returns the exit code, the pytest summary and the output | free |

## fleet.toml

One file is the whole configuration, and the server runs nothing that isn't in it.

```toml
[fleet]
max_output_chars = 40000     # past this, the result is cut and points at the saved file
stop_grace_seconds = 5       # a stopped call gets an interrupt, then this long, then a kill
deny_paths = ["~/.*"]        # the default: no path argument inside ~/.ssh, ~/.aws and the like, or holding them

[tools.fix_code]
description = """Fix a small Python repo whose tests fail ... Costs real money: at most max_usd."""
cwd = "apps/code-fixer"                              # relative to this file, or absolute
command = [".venv/bin/python", "fix.py", "--json"]   # an argv list: no shell ever runs it
timeout_seconds = 1200

[tools.fix_code.args.repo_path]
type = "path"            # absolute, an existing folder, passed resolved
positional = true        # positionals go last, in the order written
# within = "~/code"      # optional: the folder (or a list of folders) it must be inside

[tools.fix_code.args.max_usd]
type = "float"
flag = "--max-usd"
default = 0.50
min = 0.01
max = 0.50               # the cap: a caller can ask for less, never more
```

- A tool is a description (what the model reads, so put the costs there), a working folder, an argv list, a timeout, and its arguments.
- Argument types are `string`, `int`, `float`, `bool` and `path`. An argument with no `default` is required. A `bool` with a flag passes the flag when it's true.
- A number above its `max` is moved down to the `max`. One below its `min` is refused before anything runs, so a caller asking for $0 doesn't get a paid run. A non-number, NaN or infinity is refused too.
- A `path` is refused when it's inside a `deny_paths` entry or holds one. The default, `["~/.*"]`, covers every hidden folder and file in your home folder (`~/.ssh`, `~/.aws`, `~/.config`, `~/.docker`…), so the home folder itself and everything above it are refused too, while a project like `~/code/app` is fine. A symlink into one of those folders is refused as well. Entries take `~` and `*`, relative ones are relative to the TOML, and `deny_paths = []` turns it off. A `path` argument can also have `within`, a folder or a list of folders it must be inside.
- A string that starts with `-` is refused, because the agent's own parser would read it as an option and could override a capped flag.
- Anything the server doesn't understand stops it at startup with the file and line: an unknown key, a command written as a string, an argument with no type, a `max` below `min`.
- `mcp-fleet --check` runs those checks and says which programs aren't installed yet. `mcp-fleet --list` shows every tool, its arguments and caps.

## The result contract

Every tool is a CLI that prints progress on stderr and exactly one JSON object on stdout:

```json
{"agent": "research-agent", "status": "ok", "output": "# Brief…", "error": null,
 "cost_usd": 0.22, "seconds": 73.4, "artifacts": {"brief": "…/runs/x.md", "trace": "…/runs/x.json"}}
```

- The last stdout line is the result. If that line isn't a JSON object, the server tries the whole of stdout, so a result printed as pretty JSON still counts. A `status` other than `"ok"` comes back as a tool error that says what was spent (`cost_usd`) and where the trace is.
- Lines on stderr that start like `[3/6]` become MCP progress notifications.
- Output past `max_output_chars` is cut and points at the first artifact that isn't the trace. Claude Code caps a tool result at about 25k tokens.

## What the server promises

- Each call runs the TOML's argv plus the checked arguments. No shell runs anything.
- A caller can't raise a number above its `max`, or reach a program that isn't in the file.
- Each agent runs in its own process group, with stdin closed because the server's stdin is the protocol. When a call is cancelled or times out, or the server exits (stdin closed, SIGTERM, SIGHUP, SIGINT), the whole group gets an interrupt, then the grace period to clean up, then a kill for whatever is left. I send the interrupt first because the code fixer removes its docker container in a `finally`, and a hard kill would skip that.
- A malformed result, an odd cost, a huge stderr line, or a child the agent left holding its pipes comes back as text or a tool error. None of them crash a call that already spent money.
- stdout carries the MCP protocol, so the server never prints to it while serving.

## Threat model

Mother, my orchestrator, is the part of the fleet to worry about. It has all three legs of what Simon Willison calls [the lethal trifecta](https://simonwillison.net/2025/Jun/16/the-lethal-trifecta/): private data, untrusted content, and a way to send data out. The server itself holds no data and has no powers beyond the agents', so the risk sits with whatever calls it, and today that's Mother.

It can read files on my machine, including its notes and the agents' `.env` files with their API keys. It reads untrusted content, because the briefs these tools return are built from web pages, and it can search and fetch the web on its own. And it has a way out, since a web fetch or a search can carry data in its URL or query.

Right now, Claude Code's permissions are what hold that in check. `research` and `fix_code` aren't on my pre-approved list, so in the default mode I'm asked before every paid call. Since 2026-10-05 every web tool asks first too: search, fetch, and the scraping and browser servers. The one way out that still doesn't ask is the shell. Mother can't run shell commands itself, but agents it hands work to can, and I've left that pre-approved.

Whatever the caller asks for, the server keeps the TOML's limits: 4 sub-questions × 3 searches, $0.50 a fix, 300 seconds a sandbox run, and 15 minutes for a brief or 20 for a fix, after which the agent is stopped, the same as when a call is cancelled. Results get cut at 40,000 characters and point to the saved file, and the path arguments only take an absolute path to an existing folder that isn't one of my home folder's hidden folders (where the keys and tokens live) and doesn't hold one. Those caps are per call. Nothing in the server limits how many calls a client makes, so I count on the permission prompt for that.

There's no injection test for the fleet, so its catch rate is not measured. Text the agents return can carry instructions from the pages they read, and the server passes it through unchanged apart from that cut.

## Run it from this repo

The agents it calls need their own setup (see each README).

```bash
cd apps/fleet-mcp
python3.11 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover tests                  # offline tests with fake agents, free
.venv/bin/mcp-fleet --config ../../fleet.toml --check        # the repo's TOML, and which agents aren't set up yet
.venv/bin/python measure.py                                  # free: the numbers in DESIGN.md, saved in runs/
```

Claude Code starts it from `.mcp.json` at the repo root and asks once whether to trust it. Check with `claude mcp list`.

CI builds the wheel on every push, installs it into a fresh venv, checks the repo's `fleet.toml` with it, and lists the tools over stdio (`smoke.py`). Releases go to PyPI through [publish.yml](https://github.com/juddg-commits/year-of-ai/blob/main/.github/workflows/publish.yml), which I start and approve by hand, through PyPI's trusted publisher, so no PyPI token exists anywhere.

## Files

| File | What it does |
|---|---|
| `mcp_fleet/registry.py` | Reads and checks `fleet.toml` |
| `mcp_fleet/runner.py` | Runs one agent, relays progress, reads the result, stops the process group |
| `mcp_fleet/server.py` | One MCP tool per TOML block; argument checks; `--check` and `--list` |
| `smoke.py` | Starts an installed `mcp-fleet` and lists its tools through the SDK's client |
| `measure.py` | Startup time, per-call overhead and cancel-to-gone time, with a fake agent |
| `DESIGN.md` | Why it works this way, with the measured numbers |
| `SPEC.md` | The spec it was built from |
