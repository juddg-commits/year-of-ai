"""Run one agent CLI and read its result, without ever leaving it running.

The agent starts in its own process group, with stdin closed (the server's stdin is the MCP
protocol) and stdout and stderr piped. Lines like "[3/6] Searching…" on stderr become progress.
The last stdout line is the result JSON (or all of stdout, when the agent pretty-printed it).

However the call ends (done, past its timeout, cancelled by the client, the server shutting
down) the `finally` stops the whole group: an interrupt first, so the agent's own cleanup runs
(the code fixer removes its docker container in a `finally`), then a kill after the grace period
for anything still there. A hard kill alone would skip that cleanup and leave the container."""

import asyncio
import json
import math
import os
import re
import signal
import time
from collections import deque

import anyio

STAGE = re.compile(r"^\[(\d+)/(\d+)\]")   # progress lines look like "[3/6] Recovering…"
MAX_STDOUT_BYTES = 16_000_000             # the result is the last line; a runaway agent can't fill memory
MAX_LINE_CHARS = 2_000                    # of one stderr line kept for an error message
CHUNK = 65_536
DRAIN_SECONDS = 2.0                       # after the agent exits, how long its pipes get to finish

# Every agent process group still running, by its pgid (the leader's pid): what stop_all() kills
# when the server itself is told to exit.
running: dict = {}


class RunError(Exception):
    """The call failed. The message is what the caller reads: what happened, what was spent, the trace."""


def money(value) -> float:
    """cost_usd as a number. It comes from the agent's JSON: anything odd counts as unknown (nan)."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return math.nan
    return value if math.isfinite(value) and value >= 0 else math.nan


def spent(value) -> str:
    cost = money(value)
    return "unknown" if math.isnan(cost) else f"${cost:.2f}"


async def run(argv: list, cwd, timeout: float, *, name: str, progress=None, grace: float = 5.0) -> dict:
    """Run argv in cwd and return the agent's result object. Raises RunError on any failure,
    including the agent reporting status "error". `progress(done, total, message)` is awaited
    for each [n/m] stage line; a failure in it never stops the run."""
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True)
    except OSError as e:
        raise RunError(f"{name} couldn't start: {e}") from None
    running[proc.pid] = proc
    tail = deque(maxlen=15)     # the last stderr lines, for error messages
    out = bytearray()

    async def read_stdout():
        while chunk := await proc.stdout.read(CHUNK):
            out.extend(chunk)
            if len(out) > MAX_STDOUT_BYTES:
                del out[:len(out) - MAX_STDOUT_BYTES]

    async def read_stderr():
        # Read in chunks, not readline(): a line over the stream's 64 KB limit made readline() raise,
        # which ended the call and killed a paid run in the middle.
        pending = b""
        while chunk := await proc.stderr.read(CHUNK):
            lines = (pending + chunk).split(b"\n")
            pending = lines.pop()
            if len(pending) > CHUNK:
                lines.append(pending)
                pending = b""
            for raw in lines:
                await relay(raw)
        if pending:
            await relay(pending)

    async def relay(raw: bytes):
        line = raw.decode(errors="replace").strip()
        if not line:
            return
        tail.append(line[:MAX_LINE_CHARS])
        stage = STAGE.match(line)
        if progress and stage:
            try:
                await progress(int(stage[1]) - 1, int(stage[2]), line[:MAX_LINE_CHARS])
            except Exception:   # the client went away or refused it: the run goes on
                pass

    finished = anyio.Event()   # both pipes read to the end
    readers = [read_stdout, read_stderr]

    async def read(reader):
        try:
            await reader()
        except Exception as e:   # a pipe that fails mustn't end a run that may have spent money
            tail.append(f"(reading the agent's output failed: {type(e).__name__}: {e})")
        finally:
            readers.remove(reader)
            if not readers:
                finished.set()

    async def exit_then_drain(group):
        # proc.wait() alone also waits for the pipes to close, so a child the agent left behind holding
        # them would hang the call past the agent's exit and lose its result. Poll the exit instead.
        while proc.returncode is None:
            with anyio.move_on_after(0.05):
                await proc.wait()
        with anyio.move_on_after(DRAIN_SECONDS):
            await finished.wait()
        group.cancel_scope.cancel()

    try:
        try:
            with anyio.fail_after(timeout):
                async with anyio.create_task_group() as group:
                    for reader in list(readers):
                        group.start_soon(read, reader)
                    group.start_soon(exit_then_drain, group)
        except TimeoutError:
            raise RunError(f"{name} ran past {timeout:g}s and was stopped. What it spent is unknown here; "
                           "its trace, if it saved one, is in its runs folder.") from None
    finally:
        await stop(proc, grace)
        running.pop(proc.pid, None)
    return read_result(name, out, proc.returncode, tail, time.monotonic() - started)


def parse_result(out: bytes):
    """The result object from the agent's stdout: its last line, or else the whole of stdout, so a
    result printed as pretty JSON isn't lost. None when neither is a JSON object."""
    text = out.decode(errors="replace").strip()
    lines = text.splitlines()
    for candidate in ([lines[-1]] if lines else []) + [text]:
        try:
            result = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(result, dict):
            return result
    return None


def read_result(name: str, out: bytes, code, tail, seconds: float) -> dict:
    result = parse_result(out)
    if result is None:
        last = "\n".join(tail) or "(nothing on stderr)"
        raise RunError(f"{name} exited {code} after {seconds:.0f}s without a result. What it spent is unknown here. "
                       f"Last output:\n{last}")
    if result.get("status") != "ok":
        artifacts = result.get("artifacts") if isinstance(result.get("artifacts"), dict) else {}
        trace = artifacts.get("trace")
        error = result.get("error") or "failed"
        raise RunError(f"{error} (spent {spent(result.get('cost_usd'))})" + (f"\ntrace: {trace}" if trace else ""))
    return result


async def stop(proc, grace: float) -> None:
    """Interrupt the agent's group, wait up to `grace` seconds, then kill whatever is left of it.
    Shielded, so a cancelled call still waits for its agent; the kill is in a `finally`, so even a
    second cancellation can't skip it."""
    try:
        if proc.returncode is None:
            signal_group(proc.pid, signal.SIGINT)
            with anyio.CancelScope(shield=True):
                with anyio.move_on_after(grace):
                    await proc.wait()
    finally:
        signal_group(proc.pid, signal.SIGKILL)   # the leader if it ignored the interrupt, and anything it left
        if proc.returncode is None:
            with anyio.CancelScope(shield=True):
                with anyio.move_on_after(5):
                    await proc.wait()
        # Release the pipes now: a transport left open (pipes a stray child held when the readers stopped)
        # would be closed later by the garbage collector, after the event loop is gone. No public API has it.
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            transport.close()


def signal_group(pgid: int, sig) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):   # the group is gone (or a zombie we can't signal)
        pass


def stop_all(grace: float = 1.0) -> None:
    """For the server's own exit (SIGTERM, SIGHUP, atexit): interrupt every running agent's group,
    give them `grace` seconds, then kill. Synchronous: it runs from a signal handler or atexit."""
    groups = list(running)
    for pgid in groups:
        signal_group(pgid, signal.SIGINT)
    deadline = time.monotonic() + grace
    while groups and time.monotonic() < deadline:
        groups = [pgid for pgid in groups if alive(pgid)]
        time.sleep(0.05)
    for pgid in list(running):
        signal_group(pgid, signal.SIGKILL)


def alive(pgid: int) -> bool:
    try:
        os.waitpid(pgid, os.WNOHANG)   # reap the leader if it exited, so a zombie doesn't count
    except ChildProcessError:
        pass
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
