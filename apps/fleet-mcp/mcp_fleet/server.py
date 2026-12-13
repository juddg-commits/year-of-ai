"""The fleet's MCP server: one tool per block in fleet.toml, each a CLI that follows the result contract.

    mcp-fleet --config fleet.toml           # serve over stdio (Claude Code starts it from .mcp.json)
    mcp-fleet --config fleet.toml --check   # check the file and exit
    mcp-fleet --config fleet.toml --list    # show each tool, its arguments and caps, and exit

Each call: check the arguments against the TOML (types, caps, paths), build the argv the TOML
lists, run it (runner.py), and return the result as text. The server runs nothing that isn't in
the file and never runs a shell.

stdout belongs to the MCP protocol (JSON-RPC over stdio): while serving, nothing here prints to it."""

import argparse
import atexit
import glob
import inspect
import math
import os
import signal
import sys
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from . import __version__, registry, runner
from .registry import Arg, Fleet, Tool

CONTEXT = registry.RESERVED   # the server's own parameter, never shown to the client; no argument may take the name
PY_TYPES = {"string": str, "int": int, "float": float, "bool": bool, "path": str}


def check_args(tool: Tool, given: dict, deny: tuple = registry.DEFAULT_DENY_PATHS) -> dict:
    """Every argument's value, checked against the TOML: a number above its max is moved down to it,
    and one below its min, like anything that can't be passed safely, is refused before the agent
    runs. Raises ToolError."""
    values = {}
    for arg in tool.args:
        if arg.name not in given or given[arg.name] is None:
            if arg.required:
                raise ToolError(f"{arg.name} is required")
            values[arg.name] = arg.default
            continue
        values[arg.name] = check_value(arg, given[arg.name], deny)
    return values


def check_value(arg: Arg, value, deny: tuple = registry.DEFAULT_DENY_PATHS):
    if arg.type in ("int", "float"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ToolError(f"{arg.name} must be a finite number")
        if arg.type == "int":
            if value != int(value):
                raise ToolError(f"{arg.name} must be a whole number")
            value = int(value)
        else:
            value = float(value)
        if arg.min is not None and value < arg.min:
            # Refused, not raised to the floor: a caller asking for $0 must not get a paid run.
            raise ToolError(f"{arg.name} is {value:g}, below its minimum of {arg.min:g}; nothing ran")
        if arg.max is not None:
            value = min(value, arg.max)   # the cap: a caller can ask for less, never more
        return int(value) if arg.type == "int" else float(value)
    if arg.type == "bool":
        if not isinstance(value, bool):
            raise ToolError(f"{arg.name} must be true or false")
        return value
    if not isinstance(value, str):
        raise ToolError(f"{arg.name} must be a string")
    if "\x00" in value:
        raise ToolError(f"{arg.name} can't contain a NUL character")
    if arg.type == "path":
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ToolError(f"{arg.name} must be an absolute path")
        if not path.is_dir():
            raise ToolError(f"{path} is not a directory")
        path = path.resolve()
        check_path(arg, path, deny)
        return str(path)
    if value.startswith("-"):
        # The agent's own parser would read it as an option: "--max-usd=5" as a question could
        # override a capped flag the server set.
        raise ToolError(f"{arg.name} can't start with '-' (the agent would read it as an option)")
    return value


def denied(pattern: str) -> list:
    """(the path, its target) for each path a deny_paths entry names now: ~ expanded, * matched. The
    path has its folder resolved but not its own name, so a symlink like ~/.zshrc pointing into a repo
    doesn't make that repo's parent folder "hold" it; the target is checked for what's inside it."""
    pattern = os.path.expanduser(pattern)
    paths = sorted(glob.glob(pattern)) if glob.has_magic(pattern) else [pattern]
    return [(Path(p).absolute().parent.resolve() / Path(p).name, Path(p).resolve()) for p in paths]


def check_path(arg: Arg, path: Path, deny: tuple) -> None:
    """A resolved folder a caller named: refused when it's inside a denied path (or its target, if
    that's a symlink), or holds one (so $HOME itself, which holds ~/.ssh, is refused), or is outside
    the argument's `within` folders. Raises ToolError."""
    for pattern in deny:
        rule = f"deny_paths entry {pattern!r} in fleet.toml"
        for written, target in denied(pattern):
            if path in (written, target):
                raise ToolError(f"{arg.name}: {path} may hold secrets, so the server refuses it ({rule})")
            if path.is_relative_to(written) or path.is_relative_to(target):
                raise ToolError(f"{arg.name}: {path} is inside {written}, which may hold secrets, "
                                f"so the server refuses it ({rule})")
            if written.is_relative_to(path):
                raise ToolError(f"{arg.name}: {path} holds {written}, which may hold secrets; "
                                f"name the project's own folder ({rule})")
    if arg.within and not any(path.is_relative_to(root) for root in arg.within):
        raise ToolError(f"{arg.name}: {path} is outside {' and '.join(map(str, arg.within))}, "
                        "the only folders this tool takes")


def build_argv(tool: Tool, values: dict, program: str) -> list:
    """The command as the TOML lists it, then the flags in the order written, then the positionals."""
    argv = [program, *tool.command[1:]]
    for arg in tool.args:
        if arg.positional:
            continue
        value = values[arg.name]
        if arg.type == "bool":
            if value:
                argv.append(arg.flag)
        else:
            argv += [arg.flag, text(value)]
    argv += [text(values[arg.name]) for arg in tool.args if arg.positional]
    return argv


def text(value) -> str:
    return repr(value) if isinstance(value, float) else str(value)


def as_text(result: dict, max_chars: int) -> str:
    """The result as an LLM reads it best: a one-line header, where the files are, then the output,
    cut at max_chars with a pointer to the saved file. Every field comes from the agent, so each is
    coerced: a malformed result must not crash a call that already spent money."""
    output = result.get("output")
    if output is None:
        output = ""
    elif not isinstance(output, str):
        output = str(output)
    files = result.get("artifacts") if isinstance(result.get("artifacts"), dict) else {}
    if len(output) > max_chars:
        saved = next((str(p) for name, p in files.items() if name != "trace"), None) or files.get("trace")
        output = output[:max_chars] + f"\n\n[cut at {max_chars:,} characters; the full text is in {saved or 'its runs folder'}]"
    try:
        seconds = f"{float(result.get('seconds') or 0):.0f}s"
    except (TypeError, ValueError):
        seconds = "?s"
    header = f"{result.get('agent') or '?'} · {runner.spent(result.get('cost_usd', 0))} · {seconds}"
    return "\n".join([header] + [f"{name}: {path}" for name, path in files.items()] + ["", output])


def make_tool(tool: Tool, fleet: Fleet):
    """An async function the SDK can register: its signature is built from the TOML's arguments, so
    the input schema the client sees is exactly those, with the server's context parameter hidden."""

    async def call(**kwargs) -> str:
        ctx = kwargs.pop(CONTEXT, None)
        values = check_args(tool, kwargs, fleet.deny_paths)
        program = tool.executable()
        if not program:
            raise ToolError(f"{tool.name} isn't installed: {tool.command[0]} isn't in {tool.cwd} "
                            "(set up that agent as its README says)")
        progress = ctx.report_progress if ctx is not None else None
        try:
            result = await runner.run(build_argv(tool, values, program), tool.cwd, tool.timeout,
                                      name=tool.name, progress=progress, grace=fleet.stop_grace)
        except runner.RunError as e:
            raise ToolError(str(e)) from None
        return as_text(result, fleet.max_output_chars)

    params, annotations = [], {}
    for arg in tool.args:
        note = arg.description
        if arg.min is not None or arg.max is not None:
            note += f" From {arg.min if arg.min is not None else 'any'} to {arg.max if arg.max is not None else 'any'}."
            if arg.max is not None:
                note += f" A value above {arg.max:g} is moved down to {arg.max:g}."
            if arg.min is not None:
                note += f" A value below {arg.min:g} is refused."
        if arg.type == "path":
            note += " An absolute path to an existing folder"
            note += f" inside {' or '.join(map(str, arg.within))}." if arg.within else "."
        kind = Annotated[PY_TYPES[arg.type], Field(description=note.strip() or None)]
        default = inspect.Parameter.empty if arg.required else arg.default
        params.append(inspect.Parameter(arg.name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=kind))
        annotations[arg.name] = kind
    params.append(inspect.Parameter(CONTEXT, inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Context))
    annotations[CONTEXT] = Context
    annotations["return"] = str
    call.__signature__ = inspect.Signature(params, return_annotation=str)
    call.__annotations__ = annotations
    call.__name__ = call.__qualname__ = tool.name.replace("-", "_")
    call.__doc__ = tool.description
    return call


def build(fleet: Fleet) -> MCPServer:
    server = MCPServer("fleet", version=__version__)   # named explicitly: mcp 2.x changed the default name
    for tool in fleet.tools.values():
        server.add_tool(make_tool(tool, fleet), name=tool.name, description=tool.description,
                        structured_output=False)
    return server


def exit_on_signal(signum, frame):
    """SIGTERM, SIGHUP or SIGINT: stop every agent still running, then exit. (Left to the SDK, SIGINT
    stopped the agents but the server waited on its stdin reader until the client closed the pipe.) A signal handler can't wait
    on the event loop, so this is synchronous, with a short grace for the agents' own cleanup."""
    runner.stop_all(grace=1.0)
    os._exit(128 + signum)


def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(prog="mcp-fleet", description="One MCP server for every CLI agent in a fleet.toml.")
    p.add_argument("--config", default="fleet.toml", help="the fleet.toml to serve (default: ./fleet.toml)")
    p.add_argument("--check", action="store_true", help="check the file, say what's missing, and exit")
    p.add_argument("--list", action="store_true", help="list the tools, their arguments and caps, and exit")
    p.add_argument("--version", action="version", version=f"mcp-fleet {__version__}")
    args = p.parse_args(argv)
    if os.name != "posix":
        # Each agent runs in its own process group and is stopped with SIGINT, then SIGKILL (os.killpg):
        # without those, a cancelled call would leave its agent running and spending.
        print("mcp-fleet: needs macOS or Linux; it stops agents through POSIX process groups, which "
              "this system doesn't have", file=sys.stderr)
        return 2
    try:
        fleet = registry.load(args.config)
    except registry.ConfigError as e:
        print(f"mcp-fleet: {e}", file=sys.stderr)
        return 2
    if args.list:
        print(registry.describe(fleet))   # not serving: stdout is the terminal's
        return 0
    if args.check:
        names = ", ".join(fleet.tools)
        print(f"{fleet.path}: OK, {len(fleet.tools)} tool{'s' if len(fleet.tools) != 1 else ''} ({names})")
        for tool in registry.missing(fleet):
            print(f"  {tool.name}: not installed yet ({tool.command[0]} isn't in {tool.cwd}); its calls will say so")
        return 0

    server = build(fleet)
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, exit_on_signal)
    atexit.register(runner.stop_all)
    for tool in registry.missing(fleet):
        print(f"mcp-fleet: {tool.name} isn't installed yet ({tool.command[0]} in {tool.cwd})", file=sys.stderr)
    try:
        server.run()     # returns when the client closes stdin; any call still running is cancelled and its agent stopped
    finally:
        runner.stop_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
