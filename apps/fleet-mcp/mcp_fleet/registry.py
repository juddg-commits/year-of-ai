"""fleet.toml: every tool the server offers, read and checked once, at startup.

Nothing that isn't in the file can run. A tool is a CLI that follows the fleet's result contract
(progress on stderr, one JSON object on stdout), given as an argv list: no shell ever runs it.
Each argument has a type. A number's max is its cap (a caller can ask for less, never more) and
a value below its min is refused. Anything the server doesn't understand stops startup with the line that's wrong."""

import keyword
import math
import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

TYPES = ("string", "int", "float", "bool", "path")
FLEET_KEYS = {"max_output_chars", "stop_grace_seconds", "deny_paths"}
TOOL_KEYS = {"description", "cwd", "command", "timeout_seconds", "args"}
ARG_KEYS = {"type", "description", "positional", "flag", "default", "min", "max", "within"}
TOOL_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
FLAG = re.compile(r"^--?[A-Za-z0-9][A-Za-z0-9_.-]*$")
MAX_TIMEOUT = 24 * 60 * 60
RESERVED = "ctx"            # the server's own context parameter

DEFAULT_MAX_OUTPUT_CHARS = 40_000   # Claude Code caps a tool result at ~25k tokens; past this, read the file
DEFAULT_STOP_GRACE = 5.0            # seconds between the interrupt and the kill when a call is stopped
# Folders a path argument can't be inside, or hold: every hidden entry in the home folder (~/.ssh, ~/.aws,
# ~/.config, ~/.docker...), which also rules out the home folder itself and everything above it.
DEFAULT_DENY_PATHS = ("~/.*",)


class ConfigError(ValueError):
    """fleet.toml is wrong. The message names the file, the line when it can be found, and what to change."""


_REQUIRED = object()   # an argument with no default


@dataclass(frozen=True)
class Arg:
    name: str
    type: str
    description: str = ""
    positional: bool = False
    flag: str | None = None
    default: object = _REQUIRED
    min: float | None = None
    max: float | None = None
    within: tuple = ()      # for a path: the folders it must be inside (none: anywhere deny_paths allows)

    @property
    def required(self) -> bool:
        return self.default is _REQUIRED


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    cwd: Path
    command: tuple
    timeout: float
    args: tuple = ()

    def executable(self) -> str | None:
        """The program to run, as a path, or None when it isn't there (a venv not created yet).
        A command with a slash is a path, relative to cwd; a bare name is looked up on PATH."""
        program = self.command[0]
        if "/" in program:
            path = Path(program) if Path(program).is_absolute() else self.cwd / program
            return str(path) if path.is_file() and os.access(path, os.X_OK) else None
        return shutil.which(program)


@dataclass(frozen=True)
class Fleet:
    path: Path
    tools: dict = field(default_factory=dict)
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS
    stop_grace: float = DEFAULT_STOP_GRACE
    deny_paths: tuple = DEFAULT_DENY_PATHS   # patterns, expanded at each call: ~ and * work


def load(path) -> Fleet:
    path = Path(path).expanduser().resolve()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"{path}: no such file (pass --config with the path to your fleet.toml)") from None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path}: can't read it: {e}") from None
    return parse(text, path)


def parse(text: str, path: Path) -> Fleet:
    """Check every key of the file and build the Fleet. Raises ConfigError on the first problem."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: not valid TOML: {e}") from None
    lines = text.splitlines()

    def fail(message: str, table: tuple, key: str | None = None):
        line = locate(lines, table, key)
        where = f"{path}:{line}" if line else str(path)
        raise ConfigError(f"{where}: {message}")

    unknown(data, {"fleet", "tools"}, (), fail)
    settings = data.get("fleet", {})
    if not isinstance(settings, dict):
        fail("[fleet] must be a table", (), "fleet")
    unknown(settings, FLEET_KEYS, ("fleet",), fail)
    max_chars = settings.get("max_output_chars", DEFAULT_MAX_OUTPUT_CHARS)
    if not is_int(max_chars) or max_chars < 1_000:
        fail("max_output_chars must be a whole number, at least 1000", ("fleet",), "max_output_chars")
    grace = settings.get("stop_grace_seconds", DEFAULT_STOP_GRACE)
    if not is_number(grace) or not 0 <= grace <= 60:
        fail("stop_grace_seconds must be a number from 0 to 60", ("fleet",), "stop_grace_seconds")
    deny = settings.get("deny_paths", list(DEFAULT_DENY_PATHS))
    if not isinstance(deny, list) or not all(isinstance(d, str) and d.strip() and "\x00" not in d for d in deny):
        fail("deny_paths must be a list of paths like \"~/.*\" ([] turns it off)", ("fleet",), "deny_paths")
    deny = tuple(d if d.startswith("~") or Path(d).is_absolute() else str(path.parent / d) for d in deny)

    tools_table = data.get("tools")
    if not isinstance(tools_table, dict) or not tools_table:
        fail("no tools: add at least one [tools.NAME] table", ())
    tools = {}
    for name, block in tools_table.items():
        tools[name] = parse_tool(name, block, path.parent, fail)
    return Fleet(path=path, tools=tools, max_output_chars=max_chars, stop_grace=float(grace), deny_paths=deny)


def parse_tool(name: str, block, base: Path, fail) -> Tool:
    here = ("tools", name)
    if not TOOL_NAME.match(name):
        fail(f"tool name {name!r}: use letters, digits, - and _ (64 at most), starting with a letter", here)
    if not isinstance(block, dict):
        fail(f"tools.{name} must be a table", here)
    unknown(block, TOOL_KEYS, here, fail)

    description = block.get("description")
    if not isinstance(description, str) or not description.strip():
        fail(f"tools.{name} needs a description: it's what the model reads to decide when to call it", here,
             "description" if "description" in block else None)

    command = block.get("command")
    if isinstance(command, str):
        fail(f"tools.{name}.command must be an argv list like [\"bin/agent\", \"--json\"], not a string: "
             "no shell runs it", here, "command")
    if (not isinstance(command, list) or not command
            or not all(isinstance(part, str) and part and "\x00" not in part for part in command)):
        fail(f"tools.{name}.command must be a list of one or more non-empty strings", here,
             "command" if "command" in block else None)

    cwd_text = block.get("cwd", ".")
    if not isinstance(cwd_text, str) or not cwd_text:
        fail(f"tools.{name}.cwd must be a path, relative to this file's folder or absolute", here, "cwd")
    cwd = Path(cwd_text).expanduser()
    cwd = (cwd if cwd.is_absolute() else base / cwd).resolve()
    if not cwd.is_dir():
        fail(f"tools.{name}.cwd: {cwd} is not a folder", here, "cwd")

    timeout = block.get("timeout_seconds")
    if not is_number(timeout) or not 0 < timeout <= MAX_TIMEOUT:
        fail(f"tools.{name}.timeout_seconds is required: a number of seconds above 0 and at most {MAX_TIMEOUT} "
             "(past it, the agent is stopped)", here, "timeout_seconds" if "timeout_seconds" in block else None)

    args_table = block.get("args", {})
    if not isinstance(args_table, dict):
        fail(f"tools.{name}.args must be a table of [tools.{name}.args.NAME] tables", here, "args")
    args, flags = [], set()
    for arg_name, spec in args_table.items():
        arg = parse_arg(name, arg_name, spec, fail, base)
        if arg.flag:
            if arg.flag in flags:
                fail(f"tools.{name}: two arguments use the flag {arg.flag}", ("tools", name, "args", arg_name), "flag")
            flags.add(arg.flag)
        args.append(arg)
    return Tool(name=name, description=description.strip(), cwd=cwd, command=tuple(command),
                timeout=float(timeout), args=tuple(args))


def parse_arg(tool: str, name: str, spec, fail, base: Path = Path(".")) -> Arg:
    here = ("tools", tool, "args", name)
    label = f"tools.{tool}.args.{name}"
    if not name.isidentifier() or keyword.iskeyword(name) or name.startswith("_") or not name.isascii():
        fail(f"argument name {name!r}: use a lowercase identifier like max_usd (no leading _)", here)
    if name == RESERVED:
        fail(f"argument name {name!r} is the server's own; pick another", here)
    if not isinstance(spec, dict):
        fail(f"{label} must be a table", here)
    unknown(spec, ARG_KEYS, here, fail)

    kind = spec.get("type")
    if kind not in TYPES:
        fail(f"{label} needs a type: one of {', '.join(TYPES)}", here, "type" if "type" in spec else None)
    description = spec.get("description", "")
    if not isinstance(description, str):
        fail(f"{label}.description must be a string", here, "description")

    positional, flag = spec.get("positional", False), spec.get("flag")
    if not isinstance(positional, bool):
        fail(f"{label}.positional must be true or false", here, "positional")
    if flag is not None and (not isinstance(flag, str) or not FLAG.match(flag)):
        fail(f"{label}.flag must look like --name or -n", here, "flag")
    if positional == (flag is not None):
        fail(f"{label} needs exactly one of positional = true or flag = \"--name\"", here)
    if positional and kind == "bool":
        fail(f"{label}: a bool can't be positional; give it a flag, which is passed when it's true", here, "positional")

    low, high = spec.get("min"), spec.get("max")
    for key, value in (("min", low), ("max", high)):
        if value is None:
            continue
        if kind not in ("int", "float"):
            fail(f"{label}.{key}: only int and float arguments have a range", here, key)
        if not (is_int(value) if kind == "int" else is_number(value)) or not math.isfinite(value):
            fail(f"{label}.{key} must be {'a whole number' if kind == 'int' else 'a number'}", here, key)
    if low is not None and high is not None and high < low:
        fail(f"{label}: max ({high}) is below min ({low})", here, "max")

    default = spec.get("default", _REQUIRED)
    if default is not _REQUIRED:
        if kind == "path":
            fail(f"{label}: a path can't have a default; the caller always names the folder", here, "default")
        ok = {"string": lambda v: isinstance(v, str) and "\x00" not in v,
              "int": is_int,
              "float": lambda v: is_number(v) and math.isfinite(v),
              "bool": lambda v: isinstance(v, bool)}[kind](default)
        if not ok:
            fail(f"{label}.default must be {'an' if kind == 'int' else 'a'} {kind}", here, "default")
        if low is not None and default < low or high is not None and default > high:
            fail(f"{label}.default ({default}) is outside min..max", here, "default")
        if kind == "float":
            default = float(default)

    within = spec.get("within", [])
    if "within" in spec and kind != "path":
        fail(f"{label}.within: only a path argument has one", here, "within")
    if isinstance(within, str):
        within = [within]
    if not isinstance(within, list) or not all(isinstance(w, str) and w and "\x00" not in w for w in within):
        fail(f"{label}.within must be a folder, or a list of folders", here, "within")
    roots = []
    for text in within:
        root = Path(text).expanduser()
        root = (root if root.is_absolute() else base / root).resolve()
        if not root.is_dir():
            fail(f"{label}.within: {root} is not a folder", here, "within")
        roots.append(root)
    return Arg(name=name, type=kind, description=description.strip(), positional=positional, flag=flag,
               default=default, min=low, max=high, within=tuple(roots))


def describe(fleet: Fleet) -> str:
    """What --list prints: each tool, how it runs, its arguments and their caps, and whether it's installed."""
    out = [f"{fleet.path}: {len(fleet.tools)} tool{'s' if len(fleet.tools) != 1 else ''}",
           f"path arguments can't be inside, or hold: {', '.join(fleet.deny_paths) or 'nothing (deny_paths = [])'}"]
    for tool in fleet.tools.values():
        state = "" if tool.executable() else "   NOT INSTALLED: " + tool.command[0] + " isn't there"
        out.append(f"\n{tool.name}{state}")
        out.append(f"  runs: {' '.join(tool.command)}   (in {tool.cwd}, stopped after {tool.timeout:g}s)")
        for arg in tool.args:
            how = "positional" if arg.positional else arg.flag
            default = "required" if arg.required else f"default {arg.default!r}"
            cap = f", {arg.min if arg.min is not None else '…'} to {arg.max if arg.max is not None else '…'}" \
                if arg.min is not None or arg.max is not None else ""
            inside = f", inside {' or '.join(map(str, arg.within))}" if arg.within else ""
            out.append(f"  {arg.name}: {arg.type}, {how}, {default}{cap}{inside}")
    return "\n".join(out)


def missing(fleet: Fleet) -> list:
    """Tools whose program isn't there yet. Not an error at startup (a fresh checkout has no agent
    venvs): such a tool answers each call with how to install it."""
    return [tool for tool in fleet.tools.values() if not tool.executable()]


def unknown(table: dict, allowed: set, where: tuple, fail) -> None:
    for key in table:
        if key not in allowed:
            label = ".".join(where) or "the top level"
            fail(f"unknown key {key!r} in {label} (allowed: {', '.join(sorted(allowed))})", where, key)


def is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


HEADER = re.compile(r"^\s*\[\s*([^\[\]]+?)\s*\]\s*(#.*)?$")
KEY = re.compile(r"^\s*(\"[^\"]*\"|'[^']*'|[A-Za-z0-9_-]+)\s*=")


def locate(lines: list, table: tuple, key: str | None = None) -> int | None:
    """The 1-based line of `key` in [table], or of the table's header, found by reading the text:
    tomllib keeps no positions. A key that is a sub-table ([tools.x.args] for key "args") counts too.
    None when the file uses a shape this can't follow (dotted keys, inline tables); the message
    still names the table and the key."""
    current, header_line, first_inside = (), None, None
    for number, line in enumerate(lines, 1):
        header = HEADER.match(line)
        if header:
            current = tuple(part.strip().strip("\"'") for part in header[1].split("."))
            if key is not None and current[:len(table) + 1] == table + (key,):
                return number
            if current == table:
                header_line = number
            elif first_inside is None and table and current[:len(table)] == table:
                first_inside = number
            continue
        if key is not None and current == table:
            k = KEY.match(line)
            if k and k[1].strip("\"'") == key:
                return number
    return header_line or first_inside
