# mcp-fleet: design

How the fleet server works and why, with every number and the run that produced it. The spec it was built from is [SPEC.md](SPEC.md).

## What changed from the first version

The first fleet server was 157 lines of Python with three tools written as functions: `research`, `recent_research` and `fix_code`. Each one had its own argument checks, its own caps and its own command line. Adding an agent meant editing the server and its tests.

Now the server reads one TOML file and registers a tool for each block in it. The four tools in this repo (`research`, `recent_research`, `fix_code` and the new `run_in_sandbox`) are all TOML. `run_in_sandbox` went in with no change to the server's code.

## Why a TOML file and CLIs

Each agent is its own app with its own venv, so the server can't import them. It runs their command lines instead, the same way it did before. That has a second benefit: the server only runs programs that are written in the file, so the file is the complete list of what a caller can make happen.

The description comes from the file too. That's where the costs go, in the author's own words, because the description is all the model reads before it decides to spend money.

## Arguments: clamp the top, refuse the rest

A number above its max is moved down to it, as the research tool always did with its 4 × 3 cap. A caller asking for 10 sub-questions gets 4. Refusing would just make the model retry with a smaller number, and clamping gives the same answer without the round trip.

A number below its min is refused. My first version clamped those up too, so a `max_usd` of 0 became the $0.01 floor, and a review pointed out that a caller asking for $0 got a paid run. Now 0, a negative amount or a fraction of a cent comes back as a tool error before any process starts, which is what `fix_code` did before the TOML. NaN, infinity and non-numbers are refused as well.

Strings that start with `-` are refused. The agent's own parser reads them as options, and argparse lets the last value of a repeated flag win, so a question like `--sub-questions=40` could override the cap the server just set. In this repo it happened to fail anyway (research.py then had no question and stopped), but that was luck, and another CLI's parser could take it.

## Path arguments

`fix_code` and `run_in_sandbox` copy whatever folder they're given. My first version only checked that the path was absolute and a folder, and a review showed what that allowed: `run_in_sandbox(repo_path="~/.aws", command="cat credentials")` would have printed the AWS key into the result and saved it in the code fixer's `runs/`. With `fix_code`, those files would also have gone to the model.

There are two fixes now, one in each place. The server refuses a path that is inside a `deny_paths` entry or holds one. The default is every hidden entry in the home folder (`~/.*`), so `~/.ssh`, `~/.aws`, `~/.config/gh` and `~/.docker` are refused, and so are the home folder and `/`, which hold them. A repo anywhere else under home still works, which is how I use `fix_code`. I didn't put a `within` in the repo's own TOML for the same reason: the repos I'd point it at aren't all in one folder, and the scratch ones are in the temp folder. Someone else's TOML can set one. The code fixer, which doesn't trust its caller either, now skips `credentials`, `known_hosts`, `hosts.yml`, `.npmrc` and the `.ssh`, `.aws`, `.gnupg`, `.docker`, `.kube`, `.azure` and `.config` folders when it copies, and refuses a repo inside one of those folders.

## Stopping an agent

A stray agent keeps spending money, so this part has the most tests.

Every agent starts in its own process group. When a call is cancelled, times out, or the server exits, the server sends the whole group an interrupt, waits up to `stop_grace_seconds` (5 by default), then kills whatever is left. The first server sent a hard kill straight away. That skipped the agent's own cleanup, and for the code fixer that cleanup is removing its docker container, so a hard kill could leave a container running. Killing the group also catches processes the agent started, which killing only the agent misses.

The server's own exit has four ways in: the client closes stdin, or the server gets SIGTERM, SIGHUP or SIGINT. The tests drive the real server process over stdio with an agent mid-run and check by pid that the agent and its child are gone after each one. They use raw JSON-RPC on purpose. The SDK's own stdio client kills the server's whole process tree when it closes, which would hide a server that leaves agents running, and Claude Code is the client that matters.

## Numbers

Measured with `measure.py` on my Mac (arm64, Darwin 25.5.0, Python 3.11.16, mcp 2.3.0) using a fake agent that prints its result and exits. Two runs, both saved: [sample-runs/measure-20261213-150050.json](sample-runs/measure-20261213-150050.json) and [sample-runs/measure-20261213-150058.json](sample-runs/measure-20261213-150058.json).

| Measure | Target (SPEC.md) | Measured |
|---|---|---|
| Lines of Python to add an agent | 0 | 0: all four tools are TOML blocks |
| Caps a caller can exceed | 0 | 0 in the offline tests (the clamp at each max, the refusal below each min, the `-` refusal) |
| Agents left running after a cancel, a timeout or the server exiting | 0 | 0 in the offline tests, checked by pid, including the agent's own child |
| Fresh install in CI | passes on every push | Passed on GitHub in [run 49163089391](https://github.com/juddg-commits/year-of-ai/actions/runs/49163089391): build, `twine check --strict`, a fresh venv, `--check` and the tool list |
| Startup to a tool list over stdio | no target | 364 ms and 306 ms (median of 10 starts) |
| Per-call overhead | no target | 2.2 ms and 2.4 ms: median of 20 calls through the server minus 20 runs of the same CLI directly, alternating |
| Cancel to agent gone | no target | 24 ms and 17 ms (median of 10) |
| Lines of Python | | 157 before, 816 after (735 before the review fixes on 2026-12-13) |
| Offline tests | every behaviour above | 58 in fleet-mcp, plus 3 for `--recent` in the research agent and 7 for `sandbox.py` in the code fixer |

The overhead is small next to the agents themselves: a research run takes minutes. My first version of `measure.py` ran the 20 direct calls and then the 20 server calls, and the direct median moved from 22 ms to 31 ms between two runs, which is bigger than the thing being measured. It alternates now. Those first two runs weren't kept.

The line count went up a little over five times. Most of it is the TOML checks (320 lines, so every mistake names its line) and the stopping logic.

## Found while building it

- A string starting with `-` could override a capped flag (above).
- The old server let an agent inherit its stdin, which is the MCP protocol. An agent that read stdin would have eaten the client's messages. Agents get an empty stdin now.
- A stderr line over 64 KB made the old progress reader raise, which ended the call and killed a paid run in the middle. stderr is read in chunks now.
- asyncio's `proc.wait()` also waits for the pipes to close. An agent that printed its result and exited while a child it started still held stdout would have hung the call to its timeout and lost the result. The runner polls for the exit now and gives the pipes 2 seconds.
- With SIGINT left to the SDK, the agents stopped but the server sat on its stdin reader until the pipe closed. SIGINT now exits like SIGTERM.
- The repo's network guard for tests had a gap. With `HTTPS_PROXY` pointing at a proxy on the same machine, the guard allowed the local connection and the anthropic SDK reached the API through the proxy (one request with a fake key, a 401, nothing spent). Every app's guard now clears the proxy settings and refuses the proxy's address.
- The `fleet-mcp` project on PyPI installs a top-level `fleet_mcp` module, so the package here is `mcp_fleet`, to match the `mcp-fleet` name and avoid two packages overwriting each other.

## Known issues

- If the server itself is killed with SIGKILL, it can't stop its agents. macOS has no way to tell a child its parent died, so a running agent would keep going until its own limits stop it (the code fixer's are 15 minutes and its `max_usd`).
- The caps are per call. Nothing in the server limits how many calls a client makes or what they add up to. Claude Code's permission prompt is the check on that.
- A question that really starts with `-` is refused. Rephrasing gets around it.
- The server passes each string to the agent as one argument and never runs a shell. An agent that handed that string to a shell itself would undo that, and the server can't check it. `fix.py` and `sandbox.py` both split with `shlex` and run argv lists.
- There's no injection test for the fleet (README, threat model).
- The path checks go by names and places. A secret kept in an ordinary file inside a project folder still gets copied, and a folder of secrets outside the home folder's hidden ones is only refused if `deny_paths` or `within` says so.
- macOS and Linux only. Process groups and the signals are POSIX, so on Windows the server exits at startup and says why, instead of failing on the first call it has to stop.
- `--check` exits 0 when an agent's program isn't installed, because a fresh checkout has no agent venvs. It lists them instead.

## Questions this design should answer

**Why not let each agent register its own tools?** Then the list of what can run would live in four places. One file is easier to read and to review.

**Why does a cancelled call wait for the agent?** The agent can still be spending after the caller gives up. The server waits up to the grace period so the agent's cleanup finishes, and kills it after that, before it reports anything.

**Why poll for the exit instead of waiting on it?** Waiting on it also waits for the pipes, and anything the agent left behind can hold them open (see above). It checks every 50 ms, and the overhead stayed at about 2 ms.
