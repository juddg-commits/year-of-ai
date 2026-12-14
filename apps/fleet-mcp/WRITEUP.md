# Ship #4: one server that turns any agent into a tool

This is project #4 of my Year of AI, where I'm spending a year building AI projects in public.

**What it does:** Mother, the Claude Code agent that runs my fleet, calls my other agents as tools through an MCP server. The first version had three tools written by hand in Python, each with its own checks and caps. Now there's one file, `fleet.toml`, with a block per tool: what the model reads about it, the command to run, a time limit, and each argument with its type and range. The server builds a tool from each block and runs nothing that isn't in the file. Adding an agent is one block and no code. The fourth tool, `run_in_sandbox`, went in that way, without touching the server.

It's packaged as `mcp-fleet`, so anyone with a command-line agent that prints one JSON result can serve it to Claude Code the same way.

I built it with Claude Code as my pair programmer. It did most of the typing. I decided what the server has to guarantee, how to test it, and what counts as done.

## What broke

**Stopping an agent could leave it running.** The old server sent a hard kill on a cancel. That skips the agent's own cleanup, and the code fixer's cleanup is removing its docker container, so a cancelled fix could leave a container behind. Now every agent runs in its own process group, and on a cancel, a timeout or the server's exit the whole group gets an interrupt, 5 seconds, then a kill. The tests start the real server with an agent mid-run, stop it each of the four ways a server can be told to exit, and cancel a call too. Each time they check by process ID that the agent and its child are gone.

**A caller could get around a cap with a dash.** If the model passes a question like `--sub-questions=40`, the agent's parser reads it as an option, and the last value of a flag wins. In my repo it failed anyway, but only by luck. Strings that start with `-` are refused now.

**A path could point anywhere.** A review by another model noticed that `run_in_sandbox` would take `~/.aws` or `~/.ssh` as the repo to copy. Paths inside my home folder's dot-folders are refused now, and the code fixer skips more kinds of secret files when it copies a repo.

**One long line could end a paid run.** The old progress reader crashed on a stderr line over 64 KB, which killed the agent mid-run. It reads in chunks now.

**The test guard had a hole.** My tests refuse any network call so they stay free. With a proxy set on the machine, one test still reached the API through it, with a fake key: a 401, nothing spent. Every app's guard now blocks that route.

## What I learned

- **The file is the permission list.** Because the server only runs what's in `fleet.toml`, reviewing what Mother can make happen means reading one file.
- **Clamp a cap down, but refuse a value below the floor.** A model that asks for 10 sub-questions gets 4, since refusing would just make it retry smaller. At first I clamped both ends, so a call with a $0 budget ran with a cent. Now anything below the minimum is refused before anything starts.
- **Measure overhead the fair way.** My first timing ran 20 direct calls and then 20 calls through the server, and the direct median moved from 22 ms to 31 ms between runs, more than the thing I was measuring. Alternating them fixed it: about 2 ms of overhead per call, about 0.3 seconds to start, and under 25 ms from a cancel to the agent being gone.

The server went from 157 lines to 816, mostly checks that name the line of any mistake in the file, and the stopping logic. It has 58 offline tests.

## What's next

Publishing it to PyPI through a GitHub workflow I approve for each release, then a real run through Claude Code: a free call first, then one paid call.

Code: https://github.com/juddg-commits/year-of-ai/tree/main/apps/fleet-mcp

Every number here comes from a saved run, and [DESIGN.md](DESIGN.md) names it.
