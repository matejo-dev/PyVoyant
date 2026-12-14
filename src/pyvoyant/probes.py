"""Line probes, the server's side (docs/tool-contract.md, "Observe: line probes").

A probe is installed by the agent (pyvoyant.agent), which runs inside the target. The
server never sends code that the caller wrote: a request is a JSON file in the session's
directory (pyvoyant.exchange), and what is injected with ``sys.remote_exec`` is always
the same small loader, which installs whatever requests it finds when it finally runs.
The injection is made by the target's own interpreter running as a peer of the target
(pyvoyant.peer), as list_tasks does.

One background task per session moves everything along: it injects when a request
waits and no injection is pending (a second injection would replace a pending one, so
they are never overlapped), collects captures and statuses as the agent writes them,
and notices when the target exits. Everything read back from the directory was written
by a process the target's user controls: it is parsed as untrusted, bounded and
re-checked, and taken as claims of the target.
"""

import asyncio
import collections
import contextlib
import datetime
import hashlib
import json
import logging
import math
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pyvoyant import agent, host
from pyvoyant.errors import ToolFailure
from pyvoyant.exchange import Exchange, FolderExchange, FolderPlace, Place, target_tmp, unusable
from pyvoyant.exchange import create as create_exchange
from pyvoyant.peer import SETUP_FAILED, SetupFailed, open_process
from pyvoyant.procfs import ProcFs
from pyvoyant.values import CUT_MARK, MAX_TEXT, MAX_VARIABLES, REDACTED, Redactor

log = logging.getLogger("pyvoyant")

MINIMUM = (3, 14)
INJECT_TIMEOUT_SECONDS = 15.0
POLL_SECONDS = 0.1
REMOVE_WAIT_SECONDS = 2.0
CLOSE_WAIT_SECONDS = 3.0
MAX_HELD = 1000  # captures kept per session
MAX_WAIT_MS = 600_000
CAPTURE_FILE_LIMIT = agent.PENDING_LIMIT + 65536
STATUS_LIMIT = 65536
CAPTURE_LIMIT = 64 * 1024  # one capture, as JSON
MAX_PATH = 300
MAX_STACK = agent.MAX_STACK
MAX_FUNCTIONS = 20  # names of probed functions kept per probe
# Bounds of one pass over the session's directory, whose content the target's user
# controls: entries listed, bytes of capture files read, bytes of one capture row (the
# agent's largest is under 1 MiB even when every character is escaped).
MAX_NAMES = 4096
STEP_BYTES = 8 * 1024 * 1024
ROW_LIMIT = 1024 * 1024
DROP_RANGES = 256  # ranges of dropped seq numbers kept per probe
# A probe the agent has not reported as ended this long after its expiresAt is ended by
# the server: the agent stops every probe at expiresAt by itself.
END_GRACE_SECONDS = 10.0
MAX_BACKOFF_SECONDS = 5.0  # between passes that keep failing
# While it is not known whether a scheduled loader has run, it is scheduled again after
# this long, then after twice as long each time, up to the maximum. Scheduling it again
# replaces one still waiting (the target holds one script), so the loader runs once.
REINJECT_FIRST_SECONDS = 5.0
REINJECT_MAX_SECONDS = 60.0
# What is copied into each target, and its version: a hash of exactly those bytes, so
# that an agent another release left loaded in a target is never mistaken for this one.
AGENT_SOURCE = Path(agent.__file__).read_bytes()
AGENT_VERSION = hashlib.sha256(AGENT_SOURCE).hexdigest()[:16]
MAX_VALUE = agent.MAX_VALUE
END_REASONS = ("MaxCaptures", "Expired", "Removed", "TargetExited", "Failed")
_CAPTURE_FILE = re.compile(r"cap-(p\d{1,9})-(\d{1,9})\.jsonl")
_STATUS_FILE = re.compile(r"probe-(p\d{1,9})\.json")

# Injected with sys.remote_exec: runs on the target's main thread, in a namespace of its
# own. Loads the agent of this directory once per process, then hands it the requests.
LOADER = """\
# PyVoyant probe loader: runs the probe agent of this directory (see its agent.py).
try:
    import sys
    agent = sys.modules.get("_pyvoyant_agent")
    if agent is None:
        import types
        agent = types.ModuleType("_pyvoyant_agent")
        with open(BASE + "/agent.py", "rb") as source:
            exec(compile(source.read(), BASE + "/agent.py", "exec"), agent.__dict__)
        agent.VERSION = VERSION
        sys.modules["_pyvoyant_agent"] = agent
    agent.load(BASE, VERSION)
except Exception:
    pass
"""

# Run next to the target: schedules the loader, or, without a script, only shows that it
# could (the capability check, which touches nothing in the target). Its exit code is all
# the server takes from it. The loader is scheduled by an interpreter of the target's
# version (pyvoyant.host.run_beside: the server's own when it can, ADR-0006). The check
# always runs in the target's own interpreter, with -I: sys.is_remote_debug_enabled() then
# reflects how that interpreter was built (-I ignores PYTHON_DISABLE_REMOTE_DEBUG, and no
# -X is given), which no other interpreter can tell.
INJECT = """\
import sys
if not hasattr(sys, "remote_exec"):
    sys.exit(3)
if not sys.argv[2]:
    sys.exit(0 if sys.is_remote_debug_enabled() else 7)
try:
    sys.remote_exec(int(sys.argv[1]), sys.argv[2])
except AttributeError:
    sys.exit(3)
except PermissionError:
    sys.exit(6)
except RuntimeError as error:
    if "not been compiled in" in str(error):
        sys.exit(7)
    sys.exit(4 if "not enabled" in str(error) else 5)
except BaseException:
    sys.exit(5)
"""
NO_INJECTION = 3
REMOTE_DEBUG_DISABLED = 4
NOT_PERMITTED = 6
REMOTE_DEBUG_NOT_BUILT = 7

# (pid, start ticks, path of the loader in the target or "" to check, the target's CPython
# version) -> (exit code, stderr)
Injector = Callable[[int, int, str, str | None], Awaitable[tuple[int, str]]]
# (pid, start ticks) -> where the session's directory goes (pyvoyant.exchange.target_tmp)
Locator = Callable[[int, int], Place | FolderPlace]


async def run_injector(
    pid: int, start_ticks: int, script: str, python_version: str | None
) -> tuple[int, str]:
    arguments = [str(pid), script]
    if not script:  # how the target's interpreter was built: only that interpreter knows
        done = await host.run_peer(
            pid,
            start_ticks,
            ["-I", "-S", "-c", INJECT, *arguments],
            timeout=INJECT_TIMEOUT_SECONDS,
            limit=4096,
        )
    else:
        done = await host.run_beside(
            pid,
            start_ticks,
            INJECT,
            arguments,
            python_version=python_version,
            timeout=INJECT_TIMEOUT_SECONDS,
            limit=4096,
        )
    return done.code, done.err


def _injection_error(code: int | None, stderr: str) -> str:
    """Why an injection failed, in the server's words only."""
    if code == SETUP_FAILED:
        return f"the injection could not be made: {_helper_error(stderr)}"
    if code == NO_INJECTION:
        return "the target's interpreter cannot schedule scripts (sys.remote_exec needs CPython 3.14+)"
    if code == REMOTE_DEBUG_DISABLED:
        return "remote debugging is disabled in the target"
    if code == REMOTE_DEBUG_NOT_BUILT:
        return "the target's interpreter was built without remote debugging (--without-remote-debug)"
    if code == NOT_PERMITTED:
        return (
            "the server may not write to the target's memory (where the kernel's Yama module restricts "
            "tracing, only a server running the target's CPython version, with CAP_SYS_PTRACE, may)"
        )
    if code is None:
        return f"the injection gave no answer in {INJECT_TIMEOUT_SECONDS:.0f} s"
    return f"the injection failed (exit code {code})"


def _helper_error(stderr: str) -> str:
    """The launcher's own message (the interpreter's stderr is discarded by the launcher)."""
    rows = [row.strip() for row in stderr.splitlines() if row.startswith("pyvoyant.peer: ")]
    return rows[-1].removeprefix("pyvoyant.peer: ")[:300] if rows else "the helper could not be started"


def _iso(seconds: float, *, milliseconds: bool = False) -> str:
    moment = datetime.datetime.fromtimestamp(seconds, datetime.UTC)
    text = moment.isoformat(timespec="milliseconds" if milliseconds else "seconds")
    return text.replace("+00:00", "Z")


def _version(text: str | None) -> tuple[int, int] | None:
    try:
        major, minor = (text or "").split(".")[:2]
        return int(major), int(minor)
    except ValueError:
        return None


def _cut(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError
    return value if len(value) <= limit else value[:limit] + CUT_MARK


def _number(value: Any, low: int = 0, high: int = 2**63) -> int:
    if type(value) is not int or not low <= value < high:
        raise ValueError
    return value


def _disabled_by(arguments: list[bytes], environment: list[bytes]) -> str | None:
    for first, second in zip(arguments, [*arguments[1:], b""], strict=True):
        if first == b"-Xdisable-remote-debug" or (first == b"-X" and second == b"disable-remote-debug"):
            return "Remote debugging is disabled in the target (-X disable-remote-debug)."
    for row in environment:
        key, _, value = row.partition(b"=")
        if key == b"PYTHON_DISABLE_REMOTE_DEBUG" and value:
            return "Remote debugging is disabled in the target (PYTHON_DISABLE_REMOTE_DEBUG is set)."
    return None


def remote_debugging_disabled(pid: int, start_ticks: int) -> str | None:
    """The switch that disables remote debugging in the target, if its command line or
    environment shows one (`-X disable-remote-debug`, PYTHON_DISABLE_REMOTE_DEBUG). On Windows
    only the command line is read: another process's environment is not offered by any
    documented call, and the injection reports that switch itself."""
    if host.WINDOWS:
        from pyvoyant import winapi

        try:
            with winapi.opened(pid, start_ticks) as handle:
                line = winapi.command_line(handle)
        except winapi.Gone:
            return None
        return _disabled_by([word.encode() for word in (line or "").split()], [])
    try:
        process = open_process(pid, start_ticks)
    except SetupFailed:
        return None
    try:
        arguments = _read_all(process, "cmdline").split(b"\0")
        environment = _read_all(process, "environ").split(b"\0")
    except OSError:
        return None  # cannot be told from here: the injection itself will say
    finally:
        os.close(process)
    return _disabled_by(arguments, environment)


def _read_all(process: int, name: str, limit: int = 1024 * 1024) -> bytes:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=process)
    try:
        data = bytearray()
        while len(data) < limit and (chunk := os.read(descriptor, 65536)):
            data += chunk
        return bytes(data)
    finally:
        os.close(descriptor)


@dataclass
class Probe:
    probe_id: str
    file: str
    line: int | None
    max_captures: int
    expires_at: float
    state: str = "Pending"
    functions: list[str] = field(default_factory=list)
    captured: int = 0
    written: int = 0
    target_dropped: int = 0
    collected: int = 0  # capture rows taken from the directory, valid or not
    install_ms: float | None = None
    end_reason: str | None = None
    error: str | None = None
    removing: bool = False

    def info(self) -> dict[str, Any]:
        shown: dict[str, Any] = {"probeId": self.probe_id, "file": self.file}
        if self.line is not None:
            shown["line"] = self.line
        shown["functions"] = self.functions
        shown["state"] = self.state
        shown["captured"] = self.captured
        shown["maxCaptures"] = self.max_captures
        shown["expiresAt"] = _iso(self.expires_at)
        if self.install_ms is not None:
            shown["installMs"] = self.install_ms
        if self.end_reason is not None:
            shown["endReason"] = self.end_reason
        if self.error is not None:
            shown["error"] = self.error
        return shown

    def end(self, reason: str, error: str | None = None) -> None:
        if self.state != "Ended":
            self.state = "Ended"
            self.end_reason = reason
            self.error = error

    @property
    def finished(self) -> bool:
        """Ended, and every capture it wrote has been collected: nothing more will arrive."""
        return self.state == "Ended" and self.collected >= self.written


@dataclass
class _Batch:
    """What one pass found in the session's directory, parsed and not yet trusted."""

    rows: dict[str, list[Any]] = field(default_factory=dict)  # per probe; None: not a JSON row
    listed: set[str] = field(default_factory=set)  # probes that have capture files there
    complete: bool = True  # every capture file there was taken in this pass
    statuses: dict[str, Any] = field(default_factory=dict)
    agent: Any = None


def _parse(raw: bytes | None, limit: int) -> Any:
    if raw is None or len(raw) > limit:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


def _gather(exchange: Exchange, allowance: dict[str, int], statuses: list[str]) -> _Batch:
    """Reads the directory, bounded: run off the event loop.

    At most ``allowance[probe]`` rows are parsed per probe (what its maxCaptures leaves),
    at most STEP_BYTES of capture files are read, and at most MAX_NAMES entries are
    listed. Capture files of a probe with nothing left to accept, or of no probe of this
    session, are deleted unread.
    """
    batch = _Batch()
    names, batch.complete = exchange.names(MAX_NAMES)
    files: dict[str, list[tuple[int, str]]] = {}
    for name in names:
        match = _CAPTURE_FILE.fullmatch(name)
        if match:
            files.setdefault(match.group(1), []).append((int(match.group(2)), name))
    batch.listed = set(files)
    budget = STEP_BYTES
    for probe_id in sorted(files):
        for _order, name in sorted(files[probe_id]):
            left = allowance.get(probe_id, 0)
            if left <= 0:
                exchange.remove(name)
                continue
            if budget <= 0:
                batch.complete = False
                continue
            raw = exchange.read(name, CAPTURE_FILE_LIMIT) or b""
            exchange.remove(name)
            budget -= len(raw)
            rows = batch.rows.setdefault(probe_id, [])
            taken = 0
            # Split no further than what can still be accepted: the rest is ignored.
            for piece in raw.split(b"\n", left)[:left]:
                if piece.strip():
                    rows.append(_parse(piece, ROW_LIMIT))
                    taken += 1
            allowance[probe_id] = left - taken
    for probe_id in statuses:
        shown = _parse(exchange.read(f"probe-{probe_id}.json", STATUS_LIMIT), STATUS_LIMIT)
        if shown is not None:
            batch.statuses[probe_id] = shown
    batch.agent = _parse(exchange.read("agent.json", STATUS_LIMIT), STATUS_LIMIT)
    return batch


def _counted(claim: Any) -> int | None:
    return claim if type(claim) is int and claim >= 0 else None


class ProbeSession:
    """The probes of one session, and the task that keeps them moving."""

    def __init__(
        self,
        pid: int,
        start_ticks: int,
        procfs: ProcFs,
        injector: Injector,
        locator: Locator,
        redactor: Redactor,
        python_version: str | None = None,
    ):
        self.pid = pid
        self.start_ticks = start_ticks
        self.python_version = python_version  # decides which interpreter injects (run_injector)
        self._procfs = procfs
        self._inject = injector
        self._locate = locator
        self._redactor = redactor
        self.exchange: Exchange | FolderExchange | None = None
        self._retired: list[Exchange | FolderExchange] = []  # replaced while a read might still use them
        self.probes: dict[str, Probe] = {}
        self._counter = 0
        self._captures: collections.deque[dict[str, Any]] = collections.deque()
        self._seq = 0
        # Per probe, ranges of seq numbers that were dropped: [first, last, count]. A range
        # whose count is smaller than its span was merged from older ones (see _book).
        self._drops: dict[str, collections.deque[list[int]]] = {}
        self._changed = asyncio.Condition()
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._reading: asyncio.Future | None = None
        # An injection is under way: no other is made until the requests it was made
        # for are taken or withdrawn.
        self._injection_pending = False
        # The loader may still run in the target: its files must stay (a scheduled script
        # whose file has gone makes the target print a traceback).
        self._loader_may_run = False
        self._injected_for: set[str] = set()
        self._withdrawn: set[str] = set()
        self._runs = 0
        self._runs_at_injection = 0
        self._reinject_at = 0.0  # monotonic time after which a pending loader is scheduled again
        self._reinject_delay = REINJECT_FIRST_SECONDS
        self._exited = False
        self.closed = False

    # --- tools ------------------------------------------------------------------------

    async def set_probe(
        self,
        file: str,
        content: str | None,
        line: int | None,
        max_captures: int,
        interval_ms: int,
        ttl_ms: int,
        timeout_ms: int,
    ) -> dict[str, Any]:
        exchange = self._ensure_exchange()
        probe_id = f"p{self._counter + 1}"
        expires_at = time.time() + ttl_ms / 1000
        request = {
            "probeId": probe_id,
            "file": file,
            "content": content,
            "line": line,
            "maxCaptures": max_captures,
            "intervalMs": interval_ms,
            "expiresAt": expires_at,
            "redaction": list(self._redactor.entries),
        }
        data = json.dumps(request).encode()
        if len(data) > agent.REQUEST_LIMIT:
            raise ToolFailure(
                f"The probe request is larger than {agent.REQUEST_LIMIT // 1024} KiB once encoded "
                "(characters outside ASCII take six bytes each): shorten file or content."
            )
        try:
            exchange.write(f"req-{probe_id}.json", data)
        except OSError as error:
            raise ToolFailure(
                f"The probe request could not be written in {exchange.where}: {error.strerror}."
            ) from None
        self._counter += 1
        if self._injection_pending:
            self._injected_for.add(probe_id)  # the loader still to run takes it as well
        probe = Probe(probe_id, file, line if content is None else None, max_captures, expires_at)
        self.probes[probe_id] = probe
        self._kick()
        await self._wait(lambda: probe.state != "Pending", timeout_ms)
        return probe.info()

    def listed(self) -> list[dict[str, Any]]:
        return [probe.info() for probe in self.probes.values()]

    def probe(self, probe_id: str) -> Probe:
        found = self.probes.get(probe_id)
        if found is None:
            known = ", ".join(self.probes) or "none"
            raise ToolFailure(f"There is no probe '{probe_id}' in this session (probes: {known}).")
        return found

    async def remove(self, probe_id: str, wait_seconds: float = REMOVE_WAIT_SECONDS) -> dict[str, Any]:
        probe = self.probe(probe_id)
        self._withdraw(probe)
        await self._wait(lambda: probe.state == "Ended", int(wait_seconds * 1000))
        return probe.info()

    def _withdraw(self, probe: Probe) -> None:
        exchange = self.exchange
        if probe.state == "Ended" or probe.removing or self._exited or exchange is None:
            return
        if probe.state == "Pending" and self._take_back(probe):
            probe.end("Removed")  # the agent never saw it
            return
        # Taken by the agent: armed, or about to be. Its own thread ends it.
        try:
            exchange.write(f"stop-{probe.probe_id}", b"")
        except OSError as error:
            if exchange.gone():  # the agent has ended it already: what was asked for is done
                probe.removing = True
                self._directory_gone(exchange)
                return
            raise ToolFailure(
                f"The probe could not be removed: its stop file could not be written ({error.strerror})."
            ) from None
        probe.removing = True
        if probe.state == "Armed":
            probe.state = "Removing"
        self._kick()

    def _take_back(self, probe: Probe) -> bool:
        """Withdraws a request the agent has not taken. True if it was still there."""
        if self.exchange is None or not self.exchange.remove(f"req-{probe.probe_id}.json"):
            return False
        self._withdrawn.add(probe.probe_id)
        return True

    async def captures(
        self, probe_id: str | None, after_seq: int, max_items: int, timeout_ms: int
    ) -> dict[str, Any]:
        if probe_id is not None:
            self.probe(probe_id)
        page = self._page(probe_id, after_seq, max_items)
        if not page["items"] and not page["dropped"] and not page["ended"] and timeout_ms > 0:
            await self._wait(
                lambda: (
                    (self._seq > after_seq and self._has_news(probe_id, after_seq)) or self._ended(probe_id)
                ),
                timeout_ms,
            )
            page = self._page(probe_id, after_seq, max_items)
        return page

    def _has_news(self, probe_id: str | None, after_seq: int) -> bool:
        if any(c["seq"] > after_seq and probe_id in (None, c["probeId"]) for c in reversed(self._captures)):
            return True
        return self._dropped(probe_id, after_seq, self._seq) > 0

    def _ended(self, probe_id: str | None) -> bool:
        covered = [self.probes[probe_id]] if probe_id is not None else list(self.probes.values())
        return all(probe.finished for probe in covered)

    def _dropped(self, probe_id: str | None, after_seq: int, up_to: int) -> int:
        """Dropped captures with a seq in (after_seq, up_to]. Exact, except inside a range
        merged from older ones, where it counts at most the range's own count."""
        total = 0
        for owner, ranges in self._drops.items():
            if probe_id is not None and owner != probe_id:
                continue
            for first, last, count in ranges:
                low, high = max(first, after_seq + 1), min(last, up_to)
                if low <= high:
                    total += min(count, high - low + 1)
        return total

    def _page(self, probe_id: str | None, after_seq: int, max_items: int) -> dict[str, Any]:
        matching = [c for c in self._captures if c["seq"] > after_seq and probe_id in (None, c["probeId"])]
        items = []
        budget = 256 * 1024 - 512
        for capture in matching[:max_items]:
            size = len(json.dumps(capture, ensure_ascii=False).encode()) + 2
            if items and size > budget:
                break
            budget -= size
            items.append(capture)
        cut = len(items) < len(matching)
        next_seq = items[-1]["seq"] if cut else max(self._seq, after_seq)
        return {
            "items": items,
            "nextSeq": next_seq,
            "dropped": self._dropped(probe_id, after_seq, next_seq),
            "ended": self._ended(probe_id) and not cut,
        }

    async def close(self) -> str:
        """Removes what can be removed, then forgets the probes. Never ends the target."""
        lingering: list[Probe] = []
        try:
            exchange = self.exchange
            if not self._exited and exchange is not None and exchange.gone():
                self._directory_gone(exchange)  # its probes are over: nothing lingers
            if not self._exited and self.exchange is not None:
                for probe in self.probes.values():
                    with contextlib.suppress(ToolFailure):
                        self._withdraw(probe)
                await self._wait(
                    lambda: all(p.state == "Ended" for p in self.probes.values()),
                    int(CLOSE_WAIT_SECONDS * 1000),
                )
            if self.exchange is not None and not self._exited:
                lingering = [p for p in self.probes.values() if p.state != "Ended"]
        finally:
            self.closed = True
            if self._task is not None:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            if self._reading is not None:
                await asyncio.wait([self._reading])  # a read off the loop still holds the descriptors
            if self.exchange is not None:
                with contextlib.suppress(OSError):
                    self.exchange.write("closed", b"")
                # A loader that may still run would find its file gone, and the target
                # would print a traceback; lingering probes still need their stop
                # files. The agent deletes the directory once it is done with it.
                if not lingering and not self._loader_may_run:
                    self.exchange.delete()
                self._retired.append(self.exchange)
                self.exchange = None
            for retired in self._retired:
                retired.close()
            self._retired.clear()
        if not lingering:
            return "closed"
        listed = ", ".join(f"{p.probe_id} (until {_iso(p.expires_at)})" for p in lingering)
        return (
            f"closed; probes that could not be removed yet: {listed}. Each stops capturing on its own by "
            "that time, and the target then deletes the session's directory."
        )

    async def retarget(self, pid: int, start_ticks: int) -> None:
        """The session's process was restarted under the debugger, with a new pid. The old
        process's probes end as TargetExited, as when a target exits, and their captures stay
        readable; later probes go to the new process, numbered after the old ones."""
        if self.closed or (pid, start_ticks) == (self.pid, self.start_ticks):
            return
        # The background task is stopped first, as close() does: a pass still under way
        # (a read, an injection into the old pid) must not run on the state reset below.
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._reading is not None:
            await asyncio.wait([self._reading])  # a read off the loop still holds the descriptors
        if self.closed:  # closed while this waited: close() has released everything
            return
        exchange = self.exchange
        if exchange is not None:
            with contextlib.suppress(OSError):
                await self._collect(exchange)  # what the old process wrote before it ended
        for probe in self.probes.values():
            probe.end("TargetExited")
            probe.collected = max(probe.collected, probe.written)
        if exchange is not None:
            # The old process is gone, so no loader of its can still run: nothing to keep.
            with contextlib.suppress(OSError):
                exchange.delete()
            self._retired.append(exchange)
            self.exchange = None
        for retired in self._retired:
            retired.close()
        self._retired.clear()
        self._injection_pending = False
        self._loader_may_run = False
        self._injected_for.clear()
        self._withdrawn.clear()
        # The agent counts its runs per process: the new one starts again from zero.
        self._runs = self._runs_at_injection = 0
        self.pid, self.start_ticks = pid, start_ticks
        self._exited = False
        async with self._changed:
            self._changed.notify_all()

    @property
    def loader_waiting(self) -> bool:
        """A loader was scheduled in the target and has not been seen to run yet."""
        return self._injection_pending

    # --- the background task --------------------------------------------------------------

    def _ensure_exchange(self) -> Exchange | FolderExchange:
        if self.exchange is not None and self.exchange.gone():
            self._directory_gone(self.exchange)
        if self.exchange is not None:
            return self.exchange
        place = self._locate(self.pid, self.start_ticks)
        try:
            made = create_exchange(place)
        except OSError as error:
            raise ToolFailure(
                f"The probe directory could not be made in {place.where}: {error.strerror}."
            ) from None
        finally:
            place.close()
        try:
            made.write("agent.py", AGENT_SOURCE)
            loader = f"BASE = {made.target_path!r}\nVERSION = {AGENT_VERSION!r}\n" + LOADER
            made.write("loader.py", loader.encode())
        except OSError as error:
            made.delete()
            made.close()
            raise ToolFailure(
                f"The probe agent could not be written in {made.where}: {error.strerror}."
            ) from None
        self.exchange = made
        return made

    def _directory_gone(self, exchange: Exchange) -> None:
        """The session's directory was deleted or replaced. The agent ends its probes when
        that happens; captures that were not collected are lost."""
        for probe in self.probes.values():
            if probe.removing:
                probe.end("Removed")
            else:
                probe.end("Failed", "the probe's directory in the target was deleted")
            self._drop(probe, probe.written - probe.collected)
            probe.collected = max(probe.collected, probe.written)
        self._injection_pending = False
        self._loader_may_run = False  # nothing left to protect: its file is gone already
        if self.exchange is exchange:
            self.exchange = None
            self._retired.append(exchange)  # closed once no read can be using it

    def _kick(self) -> None:
        self._wake.set()
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def _wait(self, predicate: Callable[[], bool], timeout_ms: int) -> None:
        if predicate() or timeout_ms <= 0:
            return
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout_ms / 1000), self._changed:
                await self._changed.wait_for(predicate)

    async def _run(self) -> None:
        failures = 0
        while not self.closed:
            try:
                busy = await self._step()
                failures = 0
            except Exception:
                failures += 1
                if failures == 1:  # once per run of failures, not every pass
                    log.exception("probe session of process %s", self.pid)
                busy = True
            async with self._changed:
                self._changed.notify_all()
            self._wake.clear()
            if not busy:
                await self._wake.wait()
            else:
                pause = min(POLL_SECONDS * 2**failures, MAX_BACKOFF_SECONDS)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), pause)

    async def _step(self) -> bool:
        """One pass. Returns whether anything is still under way."""
        if not self._exited and self._procfs.start_ticks(self.pid) != self.start_ticks:
            self._exited = True
        exchange = self.exchange
        if exchange is not None and not self._exited and exchange.gone():
            self._directory_gone(exchange)
        if self.exchange is not None:
            await self._collect(self.exchange)
        for retired in self._retired:
            retired.close()
        self._retired.clear()
        if self._exited:
            self._injection_pending = False
            for probe in self.probes.values():
                probe.end("TargetExited")
                probe.collected = max(probe.collected, probe.written)
            return False
        exchange = self.exchange
        if exchange is None:  # gone: its probes were ended with it
            return False
        now = time.time()
        for probe in self.probes.values():
            if probe.state == "Pending" and now >= probe.expires_at and self._take_back(probe):
                probe.end("Expired")
            elif probe.state != "Ended" and now >= probe.expires_at + END_GRACE_SECONDS:
                # The agent ends every probe by expiresAt by itself; its final word never
                # came (lost, or a request it could not answer). Captures stopped anyway.
                self._take_back(probe)
                probe.end("Removed" if probe.removing else "Expired")
        self._settle_injection(exchange)
        waiting = [
            p
            for p in self.probes.values()
            if p.state == "Pending" and exchange.exists(f"req-{p.probe_id}.json")
        ]
        # A loader not yet seen to run is scheduled again once overdue, even with nothing
        # waiting: its report may have been lost, and only a run that reports ends the doubt
        # (until then debug_attach is refused and later requests wait for it).
        overdue = self._injection_pending and time.monotonic() >= self._reinject_at
        if (waiting and not self._injection_pending) or overdue:
            await self._injection(exchange, waiting)
        return self._injection_pending or not all(probe.finished for probe in self.probes.values())

    def _settle_injection(self, exchange: Exchange) -> None:
        """An injection is over once the agent has taken a request written before its
        loader ran (one it was made for, or one written while it was pending), even if
        what the agent wrote back about its run was lost. Requests the server withdrew
        do not count: the loader may still run, and will take whatever is waiting then."""
        if not self._injection_pending:
            return
        left = {i for i in self._injected_for if exchange.exists(f"req-{i}.json")}
        if self._injected_for - left - self._withdrawn:
            self._injection_pending = False
            self._loader_may_run = False

    async def _injection(self, exchange: Exchange, waiting: list[Probe]) -> None:
        if self._injection_pending:  # again: the earlier loader was never seen to run
            self._reinject_delay = min(self._reinject_delay * 2, REINJECT_MAX_SECONDS)
        else:
            self._reinject_delay = REINJECT_FIRST_SECONDS
        self._reinject_at = time.monotonic() + self._reinject_delay
        self._runs_at_injection = self._runs
        self._injected_for = {p.probe_id for p in waiting}
        self._withdrawn = set()
        may_run_before = self._loader_may_run
        # Marked before the helper is started: a close meanwhile must keep the loader.
        self._injection_pending = True
        self._loader_may_run = True
        try:
            code, stderr = await self._inject(
                self.pid, self.start_ticks, f"{exchange.target_path}/loader.py", self.python_version
            )
            error = _injection_error(code, stderr)
        except TimeoutError:
            code, error = None, _injection_error(None, "")
        except ToolFailure as failure:
            code, error = -1, f"the injection could not be made: {failure}"
        if code == 0:
            return
        self._injection_pending = False
        if code is not None:  # never scheduled; after a timeout it may have been
            self._loader_may_run = may_run_before
        for probe in waiting:
            if self._take_back(probe):
                probe.end("Failed", error)

    async def _collect(self, exchange: Exchange) -> None:
        before = {probe.probe_id: probe.written for probe in self.probes.values()}
        allowance = {p.probe_id: p.max_captures - p.collected for p in self.probes.values()}
        statuses = [p.probe_id for p in self.probes.values() if not p.finished]
        self._reading = asyncio.get_running_loop().run_in_executor(
            None, _gather, exchange, allowance, statuses
        )
        # Shielded: cancelling the task must not let close() free the descriptors while
        # the read still uses them; close() waits for it instead.
        batch = await asyncio.shield(self._reading)
        self._admit(batch, before)

    # --- what the target wrote, made into server state: the one place ---------------------

    def _admit(self, batch: _Batch, written_before: dict[str, int]) -> None:
        """Every file of the directory is written by the target's user, so everything
        read from it is a claim. Here each claim is checked and clamped to what the
        server itself knows is possible: no probe takes more than its maxCaptures rows,
        written and dropped never exceed captured, and captured never exceeds
        maxCaptures. Every count booked here is therefore bounded by maxCaptures."""
        for probe_id, rows in batch.rows.items():
            probe = self.probes.get(probe_id)
            if probe is None:
                continue
            for row in rows[: max(0, probe.max_captures - probe.collected)]:
                probe.collected += 1
                try:
                    capture = self._capture(row, probe_id)
                except (ValueError, TypeError, KeyError, RecursionError):
                    self._drop(probe, 1)
                    continue
                self._seq += 1
                self._captures.append({"seq": self._seq, **capture})
                while len(self._captures) > MAX_HELD:
                    evicted = self._captures.popleft()
                    self._book(evicted["probeId"], evicted["seq"], evicted["seq"], 1)
        for probe_id, shown in batch.statuses.items():
            self._admit_status(self.probes[probe_id], shown)
        if batch.complete:
            for probe in self.probes.values():
                # Written before this pass listed the directory, yet no longer there:
                # deleted by someone else. Counted as dropped so that the probe can finish.
                missing = min(written_before.get(probe.probe_id, 0), probe.written) - probe.collected
                if probe.state == "Ended" and missing > 0 and probe.probe_id not in batch.listed:
                    self._drop(probe, missing)
                    probe.collected += missing
        if batch.agent is not None:
            self._admit_agent(batch.agent)

    def _admit_status(self, probe: Probe, shown: Any) -> None:
        if not isinstance(shown, dict) or shown.get("probeId") != probe.probe_id:
            return
        state = shown.get("state")
        counts = [_counted(shown.get(key, 0)) for key in ("captured", "written", "dropped")]
        if state not in ("Armed", "Ended") or None in counts:
            return
        captured, written, dropped = counts
        probe.captured = max(probe.captured, min(captured, probe.max_captures))
        probe.written = max(probe.written, min(written, probe.captured))
        target_dropped = max(probe.target_dropped, min(dropped, probe.captured - probe.written))
        self._drop(probe, target_dropped - probe.target_dropped)
        probe.target_dropped = target_dropped
        if "file" in shown:
            with contextlib.suppress(ValueError):
                probe.file = _cut(shown["file"], MAX_PATH)
        if "line" in shown:
            with contextlib.suppress(ValueError):
                probe.line = _number(shown["line"], 1, 2**31)
        functions = shown.get("functions")
        if isinstance(functions, list) and all(isinstance(f, str) for f in functions):
            probe.functions = [_cut(f, MAX_PATH) for f in functions[:MAX_FUNCTIONS]]
        install_ms = shown.get("installMs")
        if type(install_ms) in (int, float) and math.isfinite(install_ms) and install_ms >= 0:
            probe.install_ms = install_ms
        if state == "Armed" and probe.state == "Pending":
            probe.state = "Removing" if probe.removing else "Armed"
        elif state == "Ended":
            reason = shown.get("endReason")
            error = shown.get("error")
            probe.end(
                reason if reason in END_REASONS else "Failed",
                _cut(error, 500) if isinstance(error, str) else None,
            )

    def _admit_agent(self, shown: Any) -> None:
        runs = _counted(shown.get("runs")) if isinstance(shown, dict) else None
        if runs is None:
            return
        if runs > self._runs_at_injection:
            self._injection_pending = False
            self._loader_may_run = False
        self._runs = runs
        if isinstance(shown.get("error"), str):
            for probe in self.probes.values():
                if probe.state == "Pending" and self._take_back(probe):
                    probe.end(
                        "Failed",
                        "another release of PyVoyant loaded its probe agent in this target; "
                        "probes need that release, or a restart of the target",
                    )

    def _drop(self, probe: Probe, count: int) -> None:
        """Books ``count`` captures of ``probe`` as dropped, under fresh seq numbers."""
        if count <= 0:
            return
        first = self._seq + 1
        self._seq += count
        self._book(probe.probe_id, first, self._seq, count)

    def _book(self, probe_id: str, first: int, last: int, count: int) -> None:
        """O(1), and at most DROP_RANGES ranges per probe: past that, the two oldest are
        merged, and a count inside them is no longer exact."""
        ranges = self._drops.setdefault(probe_id, collections.deque())
        if ranges and ranges[-1][1] == first - 1:
            ranges[-1][1] = last
            ranges[-1][2] += count
        else:
            ranges.append([first, last, count])
        if len(ranges) > DROP_RANGES:
            oldest, older = ranges.popleft(), ranges.popleft()
            ranges.appendleft([oldest[0], older[1], oldest[2] + older[2]])

    def _capture(self, raw: Any, probe_id: str) -> dict[str, Any]:
        if not isinstance(raw, dict) or raw.get("probeId") != probe_id:
            raise ValueError
        moment = raw["time"]
        if type(moment) not in (int, float) or not 0 < moment < 2**33:
            raise ValueError
        variables = raw["locals"]
        stack = raw["stack"]
        if not isinstance(variables, list) or not isinstance(stack, list):
            raise ValueError
        shown_locals = []
        for variable in variables[:MAX_VARIABLES]:
            name = _cut(variable["name"], MAX_TEXT)
            value = _cut(variable["value"], MAX_VALUE)
            # Redacted in the target already; checked again here, by name, in case the
            # agent in the target was altered.
            entry: dict[str, Any] = {"name": name, "value": REDACTED if self._redactor.hides(name) else value}
            if variable.get("argument") is True:
                entry["argument"] = True
            shown_locals.append(entry)
        capture: dict[str, Any] = {
            "probeId": probe_id,
            "time": _iso(moment, milliseconds=True),
            "osThreadId": _number(raw["osThreadId"]),
        }
        if isinstance(raw.get("threadName"), str):
            capture["threadName"] = _cut(raw["threadName"], MAX_TEXT)
        capture["function"] = _cut(raw["function"], MAX_PATH)
        capture["file"] = _cut(raw["file"], MAX_PATH)
        capture["line"] = _number(raw["line"], 0, 2**31)
        capture["locals"] = shown_locals
        if raw.get("localsTruncated") is True or len(variables) > MAX_VARIABLES:
            capture["localsTruncated"] = True
        capture["stack"] = [
            {
                "function": _cut(f["function"], MAX_PATH),
                "file": _cut(f["file"], MAX_PATH),
                "line": _number(f["line"], 0, 2**31),
            }
            for f in stack[:MAX_STACK]
        ]
        return _shrink(capture)


def _shrink(capture: dict[str, Any]) -> dict[str, Any]:
    """Keeps one capture well under the result limit, whatever its values contain."""
    if len(json.dumps(capture, ensure_ascii=False).encode()) <= CAPTURE_LIMIT:
        return capture
    for variable in capture["locals"]:
        if len(variable["value"]) > MAX_TEXT:
            variable["value"] = variable["value"][:MAX_TEXT] + CUT_MARK
    while capture["locals"] and len(json.dumps(capture, ensure_ascii=False).encode()) > CAPTURE_LIMIT:
        capture["locals"].pop()
        capture["localsTruncated"] = True
    return capture


class ProbeManager:
    """The probes of every session, and what decides the `probes` capability."""

    def __init__(
        self,
        procfs: ProcFs,
        redactor: Redactor,
        injector: Injector = run_injector,
        locator: Locator = target_tmp,
    ):
        self._procfs = procfs
        self._redactor = redactor
        self._inject = injector
        self._locate = locator
        self._sessions: dict[str, ProbeSession] = {}

    async def capability(self, pid: int, start_ticks: int, python_version: str | None) -> dict[str, Any]:
        reason = await self._unavailable(pid, start_ticks, python_version)
        return {"available": False, "reason": reason} if reason else {"available": True}

    async def _unavailable(self, pid: int, start_ticks: int, python_version: str | None) -> str | None:
        """Every check that can be made without touching the target (none injects)."""
        version = _version(python_version)
        if version is not None and version < MINIMUM:
            return f"Line probes need CPython 3.14 or newer; this target runs {python_version}."
        disabled = remote_debugging_disabled(pid, start_ticks)
        if disabled:
            return disabled
        # The helper that would inject is started and asked only whether it could.
        try:
            code, stderr = await self._inject(pid, start_ticks, "", python_version)
            detail = _helper_error(stderr) if code == SETUP_FAILED else _injection_error(code, stderr)
        except TimeoutError:
            code, detail = None, _injection_error(None, "")
        except ToolFailure as failure:
            code, detail = -1, str(failure).rstrip(".")
        if code == REMOTE_DEBUG_NOT_BUILT:
            return f"Line probes need remote debugging: {detail}."
        if code != 0:
            return (
                f"The helper that installs probes cannot run: {detail}. It needs a CPython 3.14+ target "
                f"started as python, and {host.HELPER_ACCESS}."
            )
        try:
            place = self._locate(pid, start_ticks)
        except ToolFailure as failure:
            return str(failure)
        try:
            return unusable(place)
        finally:
            place.close()

    def session(
        self, session_id: str, pid: int, start_ticks: int, python_version: str | None = None
    ) -> ProbeSession:
        found = self._sessions.get(session_id)
        if found is None:
            found = ProbeSession(
                pid, start_ticks, self._procfs, self._inject, self._locate, self._redactor, python_version
            )
            self._sessions[session_id] = found
        return found

    async def close(self, session_id: str) -> str:
        found = self._sessions.pop(session_id, None)
        return await found.close() if found is not None else "closed"

    async def retarget(self, session_id: str, pid: int, start_ticks: int) -> None:
        found = self._sessions.get(session_id)
        if found is not None:
            await found.retarget(pid, start_ticks)

    def in_flight(self, session_id: str) -> str | None:
        """Why no other script may be scheduled in the target now, or None. The target holds
        one script waiting to run, and a debugger's would replace the probe loader."""
        found = self._sessions.get(session_id)
        if found is None:
            return None
        waiting = [p.probe_id for p in found.probes.values() if p.state in ("Pending", "Removing")]
        if waiting:
            return f"probe(s) {', '.join(waiting)} are still Pending or Removing"
        if found.loader_waiting:
            # A probe withdrawn before its loader ran: the loader is still scheduled.
            return "a probe loader is still scheduled in the target and has not run yet"
        return None
