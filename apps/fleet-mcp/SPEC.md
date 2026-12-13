# Fleet server: one MCP server for every agent, on PyPI (spec v1)

Owner: Judd · Draft: 2026-10-29 · Status: decided with Judd on 2026-10-29 (section 11); nothing open (section 12).

## 1. Problem and goal
Today `server.py` (157 lines) offers three tools: `research`, `recent_research` and `fix_code`. Each is Python: a function, its argument checks, its caps, and the command line it runs. Adding an agent means editing the server, its tests, Mother's tool list and `brain/registry.md`. The server runs only from this repo's checkout on this Mac, and only Mother calls it.

Ship #4 publishes it. It's curriculum Phase 2 #5 ("Build & publish an MCP server (PyPI/npm): a tool other people can plug into Claude Code") and items 1 and 2 of the MCP plan in `brain/goals.md`.

**Goal:** any command-line program that follows the fleet's result contract becomes an MCP tool by adding a block to one TOML file, with no Python. The server keeps what it has: caps a caller can't raise, a kill when a call is cancelled or runs long, progress relayed, long output cut and pointed at its file. It installs from PyPI with one line in `.mcp.json`. The code fixer's container runner becomes a tool too, `run_in_sandbox`.

**How we'll measure it** (targets until measured; the measured numbers go in DESIGN.md):

| Measure | Target |
|---|---|
| Lines of Python to add an agent | 0 (one TOML block) |
| Caps a caller can exceed | 0 |
| Agent processes left running after a cancel, a timeout, or the server exiting | 0 |
| Fresh install in CI: build the wheel, install it, start the server, list its tools | passes on every push |
| Server overhead per call, beyond the CLI itself | measured and reported, no target |
| Offline tests | every behaviour above, with fake agents, free |

## 2. Users
- **Mother**, through Claude Code: the only caller today. Its tool names (`mcp__fleet__research`, …) come from the server key in `.mcp.json` and the tool names in the TOML, not from the package name, so they don't change.
- **Judd's other MCP clients** later: the desktop app, a script.
- **Anyone who installs it from PyPI** with their own CLIs. They write their own TOML.

## 3. What ships
1. The package on PyPI, `mcp-fleet`, installed with `uvx` or `pip`, with a console script of the same name.
2. `fleet.toml` at the repo root: `research`, `recent_research`, `fix_code`, `run_in_sandbox`.
3. `run_in_sandbox`: a `sandbox.py --json` CLI in `apps/code-fixer/`, registered in the TOML like any agent (section 6).
4. README (install, the TOML format, the result contract, the threat model), DESIGN.md with the measured numbers, WRITEUP.md, the shipping log row, a post.
5. Tests: the 13 in `tests/test_server.py` today, ported, plus the ones in section 8, and a CI job that installs the wheel on a fresh machine.

## 4. The registry file: fleet.toml
One file is the whole configuration, and the server runs nothing that isn't in it.

```toml
# fleet.toml: every tool this server offers. Nothing not listed here can run.
[fleet]
max_output_chars = 40000     # past this, the result is cut and points at the saved file

[tools.research]
description = """Research a question on the web and return a brief in which every sentence cites its source.
Costs real money and time: $1.25 and 2.5 minutes with the defaults on the tuned run. Call recent_research first."""
cwd = "apps/research-agent"                        # relative to this file
command = [".venv/bin/python", "research.py", "--json"]
timeout_seconds = 900

[tools.research.args.question]
type = "string"
positional = true                                  # appended last, as is

[tools.research.args.sub_questions]
type = "int"
flag = "--sub-questions"
default = 4
min = 1
max = 4                                            # the cap: a caller can ask for less, never more

[tools.research.args.searches]
type = "int"
flag = "--searches"
default = 3
min = 1
max = 3

[tools.fix_code]
description = """Fix a small Python repo whose tests fail, and return a patch checked in a fresh sandbox run.
Never edits the repo. Costs real money: about $0.06 a fix on the dev eval, at most max_usd ($0.50 is the ceiling)."""
cwd = "apps/code-fixer"
command = [".venv/bin/python", "fix.py", "--json"]
timeout_seconds = 1200

[tools.fix_code.args.repo_path]
type = "path"                                      # absolute, an existing directory, passed resolved
positional = true

[tools.fix_code.args.test_command]
type = "string"
flag = "--test"
default = "python -m pytest -q"

[tools.fix_code.args.max_usd]
type = "float"
flag = "--max-usd"
default = 0.50
min = 0.01
max = 0.50
```

The rules of the file:
- A tool is a name, the description the model reads, a working directory, an argv list, a timeout, and its arguments. The description comes from the file, so the costs stay in the author's own words.
- Argument types: `string`, `int`, `float`, `bool`, `path`. `min` and `max` are the caps. A number is clamped into its range, as `research` does today; a non-number or a non-finite one is refused, as `fix_code` does today. A `path` must be absolute and an existing directory. An argument with no `default` is required.
- `command` is an argv list (a string is refused at startup). No shell runs between the server and the agent. (`fix_code`'s `test_command` travels as one argument; the fixer splits it.)
- `cwd` is relative to the TOML file's folder, or absolute. The first argv entry is checked against `cwd` at startup, so a missing venv gives today's "isn't installed" error before anything runs.
- Anything else is refused at startup with the line that's wrong: an unknown key, a missing command, an argument without a type, a `max` below `min`. `--check` runs these checks and exits without starting the server.
- The input schema the client sees is built from the `args` blocks, and the server's own context parameter never shows (today's test, kept).

## 5. How it works
1. **Start:** `mcp-fleet --config fleet.toml` (default: `./fleet.toml`). Load, validate, register one tool per block. Startup is the only time the file is read.
2. **A call:** check the arguments against the block (types, caps, paths), build argv, run it in `cwd` with stdout and stderr piped. Lines like `[3/6]` on stderr are relayed as progress. The last stdout line is the result JSON. A `status` other than `ok` becomes a tool error that says what was spent and where the trace is. Output past `max_output_chars` is cut and points at the artifact.
3. **Stopping:** a call past its timeout, a cancelled call, and the server exiting all kill the agent's process, in `finally`. (The SDK's 2.x notes say the client side no longer kills a server's children when the server exits, so the server must.)
4. **stdout is the protocol.** The server never prints to it; the agents' stdout goes to the pipe.
5. **Free listing tools.** Today `recent_research` reads `runs/*.json` inside the server. Decided (section 11): it becomes `research.py --json --recent N` in the research agent and is registered like any other tool, so the server has no special cases. Mother's tool name stays the same.

## 6. run_in_sandbox
Item 2 of the MCP plan. A new CLI in the code fixer, `sandbox.py`, follows the result contract, and the TOML registers it as `run_in_sandbox(repo_path, command="python -m pytest -q", timeout_seconds=60)`.
- It copies the repo with the fixer's limits (3,000 files, 30 MB) and runs `command` through `code_fixer.sandbox.run_tests`: a fresh container with no network, 512 MB, one CPU, 256 processes, no Linux capabilities, a read-only root and workspace, a scratch tmpfs, the image `code-fixer-sandbox:1` (Python 3.12 and pytest 8.3.5). It's killed at the timeout and in `finally`.
- Output: the exit code, the seconds, the pytest summary when the command is pytest, and the trimmed output. Artifact: the full output, saved in the fixer's `runs/`. Cost: $0.
- The command is split into argv with shlex. No shell runs it. The TOML caps the timeout at 300 seconds.
- Without docker or the image, it fails before running anything, with the install line, as the fixer's sandbox errors do today.
- It's a CLI rather than an import because the published server can't import `code_fixer`, which nobody installs, and because a CLI keeps the rule that the server only runs programs listed in the TOML. The reuse happens inside the code fixer.

## 7. Hard rules: it never
1. Runs anything that isn't in the TOML, or lets a caller raise a cap above the TOML's.
2. Runs a shell. Argv lists only.
3. Leaves an agent's process running after a cancel, a timeout, or its own exit.
4. Prints to stdout.
5. Crashes a call after money is spent. Every failure is a tool error carrying what the agent spent (`cost_usd` from the contract) and its trace path.
6. Treats a tool's output as instructions. Text passes through unchanged apart from the cut; the threat model stays the caller's (README).

## 8. How we'll know it works
- **Offline tests** (fake agents, no network, the guard from `tests/conftest.py`): the 13 today, ported, plus: the TOML checks refuse each bad shape and name its line; the client sees exactly the TOML's arguments; each type's clamp and refusal; argv built as listed; a cancelled call kills the child (a fake agent that sleeps, then a check that its pid is gone); the server exiting kills a running child; the sandbox CLI against a fake docker, as the fixer's tests already do.
- **CI on every push:** the existing matrix row, plus a job that builds the wheel, installs it into a fresh venv, runs `--check` on the repo's `fleet.toml`, starts the server over stdio and lists its tools through the SDK's client. A README that drifts fails CI, as now.
- **One real run** through Claude Code after the install from PyPI: `recent_research` (free), then one `research` or `fix_code` call Judd approves, recorded with its cost.
- **Measured for DESIGN.md:** startup time; per-call overhead against running the same fake agent's CLI directly (20 calls each); time from cancel to the child gone; lines of code before (157) and after; test count.

## 9. Packaging
- `apps/fleet-mcp/pyproject.toml`: a package `fleet_mcp/` (`server.py`, `registry.py`, `runner.py`), the console script, version 0.1.0, `requires-python >= 3.11` (tomllib is in the standard library from 3.11, so the CI row moves from 3.10 to 3.11), dependency `mcp>=2.3,<3`.
- **The SDK.** The server imports `mcp.server.fastmcp`, which mcp 2.x removed. Checked on the 2.3.0 wheel on 2026-10-29: that module now raises ModuleNotFoundError and points at the migration guide. The port is small. `FastMCP` becomes `MCPServer` from `mcp.server.mcpserver`, `ToolError` comes from `mcp.server.mcpserver.exceptions`, `Context` and `report_progress` are unchanged, the decorators are unchanged, and the server name is passed explicitly (the default changed). Pinning `mcp<2` instead would publish a package on a superseded major.
- **Install:** `uvx mcp-fleet --config fleet.toml` (uv 0.12.9 is on the Mac), or `pip install mcp-fleet`. `.mcp.json` keeps the server key `fleet`, so Mother's tool names stay `mcp__fleet__*`.
- **PyPI:** Judd's account, and a trusted publisher from a GitHub Actions workflow (`publish.yml`) that Judd approves per release, like `eval.yml`. No PyPI token on the Mac. The wheel builds with `python -m build` (1.5.0 is installed). The account and the trusted-publisher setup for `mcp-fleet` are Judd's clicks, before build step 8.
- **The MCP registry** (registry.modelcontextprotocol.io): optional and after PyPI, through its publisher CLI (`init`, `login github`, `publish`), under `io.github.juddg-commits`. Not part of the ship.

## 10. Not in v1
HTTP transport and auth, a tool that isn't a CLI, streaming partial output, re-reading the TOML while running, the coach (it has no CLI contract), Windows, the MCP registry listing, and the GitHub and Cloudflare servers (MCP plan items 3 and 4).

## 11. Decisions
**Decided by Judd (2026-10-29):** ship #4 is the fleet server, picked over the front door and the inbox router. Spec first. The sandbox tool ships with it. The spec's six questions, answered ~2:15 PM:
1. **The name:** `mcp-fleet`. `fleet-mcp` is taken on PyPI (1.1.3, "Model Context Protocol tool for Fleet DM integration", checked 2026-10-29), and PyPI treats `fleet_mcp` as the same name. The server key in `.mcp.json` stays `fleet`.
2. **Publishing:** a trusted publisher from a GitHub Actions workflow; Judd approves each release, like `eval.yml`. No PyPI token on the Mac.
3. **`recent_research`:** a flag in the research agent, `research.py --json --recent N`, registered like any other tool.
4. **The sandbox's command:** any argv the image can run. The pytest summary appears when the command is pytest.
5. **The MCP registry:** no listing in v1.
6. **Tool names:** the three stay as they are. Mother's `tools:` line gains only `run_in_sandbox`, and `brain/registry.md` gets the new tool.

**Defaults until Judd changes them:** the TOML shape in section 4; mcp 2.x; a Python 3.11 floor; the sandbox as a code-fixer CLI.

## 12. Open questions
None. Judd answered the six on 2026-10-29; the answers are in section 11.

## 13. Build order
1. Port to mcp 2.x; the 13 tests green.
2. `registry.py`: TOML load, the checks, `--check`, `--list`.
3. Tools from the TOML: schema, argument checks, argv. Move `research` and `fix_code` into `fleet.toml`; `recent_research` as a flag.
4. Kill on server exit, with its test.
5. `sandbox.py --json` in the code fixer, its TOML block, Mother's tools line, `brain/registry.md`.
6. `pyproject.toml`, the console script, the fresh-install CI job, the publish workflow (approval-gated like `eval.yml`).
7. README, DESIGN.md with the measured numbers, WRITEUP.md, the log row; the voice pass, before and after shown to Judd.
8. PyPI publish through the workflow (Judd approves the release), the real run through Claude Code, the post.

## 14. Found while writing this spec
- The fleet-mcp and research-agent venvs date from before the repo was renamed on 2026-10-01: their `pip` wrappers exec the old folder (`~/agentic business/...`) and fail, while `python` (3.11.16) still works. Rebuild both before the build starts. CI makes fresh venvs, so it isn't affected.
- The CI row for fleet-mcp runs Python 3.10. The tomllib choice moves it to 3.11.

## 15. Changed after the outside reviews (2026-12-13)
- **A number below its `min` is refused, not clamped up** (section 4 said every number is clamped). A caller asking for `max_usd = 0` got the $0.01 floor, a paid run. A value above `max` is still moved down to it.
- **The result is the last stdout line, or else all of stdout** (section 5 said the last line). A result printed as pretty JSON was lost, after the agent had finished and maybe paid.
- **A `path` has to pass `deny_paths`** (section 4 only asked for an absolute path to an existing folder). It can't be inside, or hold, any entry in `[fleet] deny_paths`, by default every hidden entry in the home folder, and a path argument can name the folders it must be `within`. A review showed `run_in_sandbox` would copy `~/.aws` and print the key.
- **No Windows at all:** the server exits at startup on a system without POSIX process groups (section 10 left Windows out of v1; now it says so instead of failing on the first stop).
