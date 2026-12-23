"""The debugger of one session: a debugpy adapter, and what the server enforces on top of it.

debugpy does the debugging. The server adds what the contract promises and debugpy does
not keep (debugpy 1.8.22): a frame id or a variables reference is
refused once the target has resumed, although debugpy would still answer it; variables
are paged here, because debugpy ignores paging; one resume at a time; a bounded buffer
of the program's output; breakpoint ids of the server's own, stable across a restart.

Three rules hold for every debugger, whatever ends it:

- It owns its adapter process, and ``close`` always reaps it: also when the tool call
  that started it is cancelled, and (through the kernel) when the server itself dies.
- Closing it, restarting it or a fault ends every call still waiting on it, with a
  final answer.
- An adapter that stops answering is a fault: it is closed and the session is Faulted.
"""

import asyncio
import contextlib
import importlib.util
import logging
import os
import shutil
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import anyio

from pyvoyant.debug import access
from pyvoyant.debug.dap import Connection, DapClosed, DapError, DapTimeout
from pyvoyant.errors import ToolFailure
from pyvoyant.host import WINDOWS, own_interpreter
from pyvoyant.procfs import ProcFs, descends

log = logging.getLogger("pyvoyant.debug")

OUTPUT_LIMIT = 64 * 1024
START_SECONDS = 30.0
REQUEST_SECONDS = 30.0
CLOSE_SECONDS = 10.0
# The longest evaluate result returned; longer ones are cut (a slice reaches the rest).
# Even as escaped JSON it stays well inside the server's limit for one result.
RESULT_CHARS = 32 * 1024
# How long debugpy's adapter waits for an injected debugger to call back before it gives
# up (its own default is 60 s). A pending attach is settled one way or the other by then.
ATTACH_GIVE_UP_SECONDS = 60.0
# debugpy 1.8.22 declares Requires-Python >=3.10, and its code runs inside the target.
MIN_TARGET_PYTHON = (3, 10)
_STREAM_LIMIT = 1024 * 1024

# Runs debugpy's adapter from the server's copy of debugpy, under any interpreter: for an
# attach it is the target's own, whose version has to match the target's. It has to run
# on every CPython debugpy supports, so nothing newer than 3.8 is used here.
#
# In stdio mode the adapter also listens on a loopback port for more clients, without
# authentication: any process in the server's network namespace could connect and drive
# the debugger, including an attach to another process of the server's user. That port
# is only needed to debug child processes, so unless they were asked for it is not opened.
#
# The adapter dies with the server, however the server ends (SIGTERM, SIGKILL, a crash):
# the kernel kills it when its parent goes (PR_SET_PDEATHSIG). A launched program goes
# with it, because debugpy's launcher ends the program when the adapter's connection
# ends; an attached process loses its debugger and runs on. Where that signal cannot be
# set (an attach runs the target's own interpreter, which may lack ctypes), a thread
# watches the parent instead and ends the adapter within half a second of its going.
# On Windows a process keeps its parent's id when the parent ends, so neither works:
# there the adapter runs in a Job Object of the server's, which Windows closes when the
# server ends, ending the adapter and the launched program with it.
ADAPTER_BOOTSTRAP = """\
import os
import sys
if sys.platform != "win32":
    try:
        import ctypes
        if ctypes.CDLL(None, use_errno=True).prctl(1, 9) != 0:  # PR_SET_PDEATHSIG, SIGKILL
            raise OSError(ctypes.get_errno(), "prctl")
    except Exception:
        import threading
        import time
        def watch(parent=int(sys.argv[3])):
            while os.getppid() == parent:
                time.sleep(0.5)
            os._exit(1)
        threading.Thread(target=watch, name="parent-watch", daemon=True).start()
    if os.getppid() != int(sys.argv[3]):
        sys.exit(1)  # the server was already gone before the lines above
sys.path.insert(0, sys.argv[1])
import debugpy
del sys.path[0]
if sys.argv[2] != "children":
    from debugpy.adapter import clients
    def serve(host, port):
        return host, 0
    clients.serve = serve
    clients.listener = None
sys.argv = [sys.argv[0]]
from debugpy.adapter.__main__ import main
main()
"""

# Run in a process the debugger attached to, before anything else is asked of it. debugpy
# replaces the functions that start processes there, so that each Python child connects to the
# adapter and waits to be told to go; but for an attach by process id the adapter tells nobody
# (clients.py, notify_of_subprocess), and those functions stay replaced after a detach. Without
# this, no child started with subprocess, multiprocessing's spawn or os.fork ever ran again,
# also once the session was closed. debugpy has no setting for it on this path: its injector
# does not pass "subProcess" on (server/cli.py, attach_to_pid). Every replaced function asks this
# one whether to act (pydev_monkey.py), so it is answered here, for as long as the process lives.
LEAVE_CHILDREN_ALONE = (
    "__import__('_pydev_bundle.pydev_monkey', fromlist=['_'])._get_apply_arg_patching = lambda: False"
)

_REASONS = {"function breakpoint": "FunctionBreakpoint", "data breakpoint": "DataBreakpoint"}
INJECT_FAILED = "Attach to PID failed"


def injection_tool_missing() -> bool:
    """Whether debugpy has no program to inject with on CPython older than 3.14.

    On Linux that program is gdb: debugpy 1.8.22 turns to lldb only when asked to, and an
    attach through lldb alone did not work (docs/tool-contract.md). On Windows it injects
    with a DLL of its own: tests/unit/test_windows_live.py attaches on every CPython it
    runs on."""
    if WINDOWS:
        return False
    return shutil.which("gdb") is None


def debugpy_home() -> str | None:
    """The directory that holds the server's debugpy package, found without importing it."""
    spec = importlib.util.find_spec("debugpy")
    if spec is None or spec.origin is None:
        return None
    return os.path.dirname(os.path.dirname(spec.origin))


def _pascal(reason: Any) -> str:
    text = str(reason or "unknown")
    return _REASONS.get(text) or "".join(word[:1].upper() + word[1:] for word in text.split())


class Signal:
    """Wakes every coroutine waiting for a change; they check their own condition again."""

    def __init__(self) -> None:
        self._futures: set[asyncio.Future[None]] = set()

    def fire(self) -> None:
        for future in self._futures:
            if not future.done():
                future.set_result(None)

    async def wait(self) -> None:
        future = asyncio.get_running_loop().create_future()
        self._futures.add(future)
        try:
            await future
        finally:
            self._futures.discard(future)


async def until(signal: Signal, predicate: Callable[[], bool], timeout: float) -> None:
    """Returns once ``predicate`` holds; raises TimeoutError after ``timeout`` seconds."""
    async with asyncio.timeout(timeout):
        while not predicate():
            await signal.wait()


class OutputBuffer:
    """The most recent output of a process, bounded."""

    def __init__(self, limit: int = OUTPUT_LIMIT):
        self._limit = limit
        self._text = ""
        self.dropped = False

    def add(self, text: str) -> None:
        self._text += text
        if len(self._text) > self._limit:
            self._text = self._text[-self._limit :]
            self.dropped = True

    def clear(self) -> None:
        self._text, self.dropped = "", False

    def tail(self, max_chars: int) -> tuple[str, bool]:
        text = self._text[-max_chars:]
        return text, self.dropped or len(text) < len(self._text)


@dataclass
class Breakpoint:
    id: int
    file: str | None = None
    line: int | None = None
    function_name: str | None = None
    condition: str | None = None
    hit_condition: str | None = None
    log_message: str | None = None
    verified: bool = False
    dap_id: int | None = None

    def describe(self) -> dict[str, Any]:
        if self.function_name is not None:
            shown: dict[str, Any] = {"id": self.id, "functionName": self.function_name}
        else:
            shown = {"id": self.id, "verified": self.verified, "file": self.file, "line": self.line}
        for key, value in (
            ("condition", self.condition),
            ("hitCondition", self.hit_condition),
            ("logMessage", self.log_message),
        ):
            if value is not None:
                shown[key] = value
        return shown

    def request(self) -> dict[str, Any]:
        sent: dict[str, Any] = (
            {"line": self.line} if self.function_name is None else {"name": self.function_name}
        )
        for key, value in (
            ("condition", self.condition),
            ("hitCondition", self.hit_condition),
            ("logMessage", self.log_message),
        ):
            if value is not None:
                sent[key] = value
        return sent


@dataclass
class LaunchSpec:
    """What a launched session runs; kept to run it again on restart_debugging."""

    python: str
    cwd: str
    program: str | None = None
    module: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    stop_at_entry: bool = False

    def configuration(self, children: bool) -> dict[str, Any]:
        configuration: dict[str, Any] = {
            "name": "pyvoyant",
            "type": "python",
            "request": "launch",
            "python": [self.python],
            "args": list(self.args),
            "cwd": self.cwd,
            "env": dict(self.env),
            "console": "internalConsole",
            # Every frame is the caller's code: a breakpoint in a library must stop too.
            "justMyCode": False,
            # Always: the process is held at its entry until its session is bound to it, so
            # that a short program cannot end first (see Debugger.launch).
            "stopOnEntry": True,
            "subProcess": children,
        }
        if self.program is not None:
            configuration["program"] = self.program
        else:
            configuration["module"] = self.module
        return configuration


class Hub:
    """What the debuggers of one server share: event order, the wait for any stop, the process
    table, and the work started in the background for child processes."""

    def __init__(self, procfs: ProcFs, allow_children: bool = False):
        self.procfs = procfs
        self.signal = Signal()
        # Whether set_auto_attach may turn on: chosen when the server starts (it opens an
        # unauthenticated port), never by a tool call.
        self.allow_children = allow_children
        self.children = False
        self.on_child: Callable[[Debugger, dict[str, Any]], None] | None = None
        self._order = 0
        self._tasks: set[asyncio.Task[Any]] = set()
        # Windows: every adapter, and what it launches, runs in this job. It is never closed
        # by the server: Windows closes it when the server's process ends, however it ends,
        # and that ends whatever is still in it (see ADAPTER_BOOTSTRAP).
        self.job: Any = None
        if WINDOWS:
            from pyvoyant.winapi import Job

            self.job = Job()

    def next_order(self) -> int:
        self._order += 1
        return self._order

    def spawn(self, coroutine: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def shutdown(self) -> None:
        """Ends the background work, before the sessions are closed: none is created after."""
        for task in list(self._tasks):
            task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*self._tasks, return_exceptions=True)


class Debugger:
    """One debugpy adapter driving one process, launched (``launch``), attached to (``attach``)
    or reported as a child of a launched one (``child``)."""

    def __init__(self, hub: Hub, kind: str, *, spec: LaunchSpec | None = None, children: bool = False):
        self.hub = hub
        self.kind = kind
        self.spec = spec
        self.children = children
        self.session: Any = None  # the pyvoyant.sessions.Session, once it exists
        self.state = "Starting"
        self.stop: dict[str, Any] | None = None
        self.exit_code: int | None = None
        self.message: str | None = None
        self.pending = False
        self.pid: int | None = None
        self.output = OutputBuffer()
        self.breakpoints: dict[int, Breakpoint] = {}
        self.exception_filters: list[str] = []
        self.sockets: list[dict[str, Any]] = []
        self._next_id = 0
        self._process: asyncio.subprocess.Process | None = None
        self._conn: Connection | None = None
        self._signal = Signal()
        self._initialized = False
        self._inject_header = False
        self._inject_failed = False
        self._closing = False
        # Each close (or restart) starts a new epoch: a call that waited through one ends.
        self._epoch = 0
        self._gone = "closed"
        self._event_seq = 0
        self._stop_token = 0
        # Each resume or end starts a new generation: what a call read in an older one is
        # not kept. _values changes when code may have run in the target while stopped.
        self._generation = 0
        self._values = 0
        self._waiting = 0
        # The order (among all sessions) of a stop or end nobody waited for, while it is true.
        self.unclaimed: int | None = None
        self._frames: set[int] = set()
        self._refs: set[int] = set()
        self._threads: set[int] | None = None
        self._variables: dict[int, list[dict[str, Any]]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()

    # -- naming and state checks ---------------------------------------------------------

    @property
    def name(self) -> str:
        return f"Session '{self.session.session_id}'" if self.session is not None else "The new session"

    @property
    def live(self) -> bool:
        """Breakpoints reach the debugger now; otherwise they are kept for the next start."""
        connected = self._conn is not None and not self._conn.closed.is_set()
        return connected and not self.pending and self.state in ("Running", "Stopped")

    def check_close(self, terminate: bool | None) -> None:
        """Refuses an end of the session that debugpy would not honour."""
        if terminate is False and self.kind == "launch":
            # debugpy's adapter ends a process it launched whenever the debugger goes away,
            # whatever terminateDebuggee says (measured with 1.8.22, and in its source).
            raise ToolFailure(
                f"{self.name} was launched by this server, and debugpy ends a process it launched "
                "when its debugger is closed: terminate=false cannot be honoured. Omit terminate "
                "to end it, or leave the session open while the process is needed."
            )

    def describe(self) -> dict[str, Any]:
        """The parts of SessionInfo that the debugger decides."""
        if self.pending:
            return {"debuggerPending": True}  # still an Observe session: its state is the session's
        return self.outcome()

    def outcome(self) -> dict[str, Any]:
        """A StopOutcome: where the session is now."""
        shown: dict[str, Any] = {"state": self.state}
        if self.state == "Stopped" and self.stop:
            shown["stop"] = dict(self.stop)
        if self.exit_code is not None:
            shown["exitCode"] = self.exit_code
        if self.state == "Faulted" and self.message:
            shown["message"] = self.message
        return shown

    def _require_debugger(self) -> Connection:
        if self.pending:
            raise ToolFailure(
                f"{self.name} is still waiting for the debugger to load in the target (its main "
                "thread has not run Python yet). session_status shows when it is ready."
            )
        if self.state == "Starting":
            raise ToolFailure(f"{self.name} is still starting: call again in a moment.")
        if self.state == "Exited":
            code = f" with exit code {self.exit_code}" if self.exit_code is not None else ""
            again = " restart_debugging runs it again;" if self.kind == "launch" else ""
            raise ToolFailure(
                f"The process of {self.name} has exited{code}. get_output shows its last output;"
                f"{again} close_session ends the session."
            )
        if self.state == "Faulted" or self._conn is None or self._conn.closed.is_set():
            raise ToolFailure(f"The debugger of {self.name} has lost its connection. Close the session.")
        return self._conn

    def _require_stopped(self) -> Connection:
        conn = self._require_debugger()
        if self.state != "Stopped":
            raise ToolFailure(
                f"{self.name} is running: this needs the target stopped. pause stops it; "
                "wait_for_any_stop waits for a breakpoint."
            )
        return conn

    async def _request(
        self, command: str, arguments: dict[str, Any] | None = None, *, check: bool = True
    ) -> dict[str, Any]:
        """One request; raises DapError only for the adapter's refusal.

        ``check=False`` while the session is being configured (Starting). No answer in
        time is a fault (the adapter, or debugpy inside the target, is stuck): the adapter
        is closed and the session becomes Faulted.
        """
        conn = self._require_debugger() if check else self._conn
        if conn is None:
            raise ToolFailure(self._lost())
        try:
            return await conn.request(command, arguments, timeout=REQUEST_SECONDS)
        except DapTimeout:
            await self._fault(
                f"The debugger did not answer '{command}' within {REQUEST_SECONDS:.0f} s, so the server "
                "closed it. A launched process ends with it; an attached one keeps running without "
                "its debugger. close_session ends the session."
            )
            raise ToolFailure(self.message or "The debugger stopped answering.") from None
        except DapClosed:
            raise ToolFailure(self._lost()) from None

    async def _ask(
        self, command: str, arguments: dict[str, Any] | None = None, *, check: bool = True
    ) -> dict[str, Any]:
        """One request; the adapter's refusal is an error of the tool."""
        try:
            return await self._request(command, arguments, check=check)
        except DapError as error:
            raise ToolFailure(f"The debugger refused {command}: {error}") from None

    def _lost(self) -> str:
        """Why a call cannot go on: its session was closed or restarted, or the debugger is gone."""
        if self._closing and self._gone in ("closed", "restarted"):
            return f"{self.name} was {self._gone} while this call waited."
        return f"The debugger of {self.name} has lost its connection. Close the session."

    async def _fault(self, message: str) -> None:
        if self.state not in ("Exited", "Faulted") and not self._closing:
            self.message = message
            self._ended("Faulted")
        await self.close(terminate=False, reason="lost")

    async def _wait(self, predicate: Callable[[], bool], timeout: float) -> None:
        """Waits for ``predicate``; a close or restart meanwhile ends the wait with an error."""
        epoch = self._epoch
        await until(self._signal, lambda: predicate() or self._epoch != epoch, timeout)
        if not predicate():
            raise ToolFailure(self._lost())

    def _still(self, generation: int) -> None:
        """What a call read is kept only if the target did not resume while it was read."""
        if generation != self._generation:
            raise ToolFailure(
                f"{self.name} resumed while this call ran, so what it read is no longer valid. "
                "Call again at the next stop."
            )

    # -- the adapter -----------------------------------------------------------------------

    async def _start_adapter(self, python: str, *, isolated: bool) -> None:
        home = debugpy_home()
        assert home is not None  # checked when the server started (tools.require_debugpy)
        argv = [python, "-I", *(["-S"] if isolated else []), "-c", ADAPTER_BOOTSTRAP, home]
        argv += ["children" if self.children else "none", str(os.getpid())]
        environment = dict(os.environ)
        environment["DEBUGPY_PROCESS_SPAWN_TIMEOUT"] = str(ATTACH_GIVE_UP_SECONDS)
        try:
            # Shielded: a cancelled call still gets the handle, so that close can reap it.
            with anyio.CancelScope(shield=True):
                options: dict[str, Any] = {
                    "stdin": asyncio.subprocess.PIPE,
                    "stdout": asyncio.subprocess.PIPE,
                    "stderr": asyncio.subprocess.DEVNULL,
                    "env": environment,
                    "limit": _STREAM_LIMIT,
                }
                if self.hub.job is not None:
                    from pyvoyant.winapi import start_in_job

                    self._process = await start_in_job(self.hub.job, argv, **options)
                else:
                    self._process = await asyncio.create_subprocess_exec(
                        *argv, start_new_session=True, **options
                    )
        except OSError as error:
            raise ToolFailure(f"The debugger could not be started with {python}: {error.strerror}.") from None
        assert self._process.stdout is not None and self._process.stdin is not None
        self._conn = Connection(
            self._process.stdout, self._process.stdin, on_event=self._on_event, on_request=self._on_request
        )
        await self._initialize()

    async def connect(self, host: str, port: int) -> None:
        """A child process's session: the adapter of its parent listens for it on loopback."""
        reader, writer = await asyncio.open_connection(host, port, limit=_STREAM_LIMIT)
        self._conn = Connection(reader, writer, on_event=self._on_event, on_request=self._on_request)
        await self._initialize()

    async def _initialize(self) -> None:
        assert self._conn is not None
        try:
            await self._conn.request(
                "initialize",
                {
                    "clientID": "pyvoyant",
                    "adapterID": "debugpy",
                    "pathFormat": "path",
                    "linesStartAt1": True,
                    "columnsStartAt1": True,
                    "supportsStartDebuggingRequest": self.children,
                },
                timeout=START_SECONDS,
            )
        except DapError as error:
            await self.close(terminate=True)
            raise ToolFailure(f"The debugger did not start: {error}") from None

    # -- events from the adapter -----------------------------------------------------------

    def _spawn(self, coroutine: Coroutine[Any, Any, Any]) -> None:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_event(self, event: str, body: dict[str, Any]) -> None:
        if event == "initialized":
            self._initialized = True
        elif event == "process":
            pid = body.get("systemProcessId")
            if type(pid) is int:
                self.pid = pid
        elif event == "stopped":
            self._stop_token += 1
            self._spawn(self._settle_stop(body, self._stop_token))
        elif event == "continued":
            if self.state == "Stopped":
                self._resumed()
        elif event == "output":
            if body.get("category") in ("stdout", "stderr") and isinstance(body.get("output"), str):
                self.output.add(body["output"])
                # The adapter's own report that the program it runs to inject the debugger
                # failed (it would otherwise go on waiting for a call back for a minute): a
                # header, then the injector's output in the next event (debugpy 1.8.22).
                if self.kind == "attach" and not self._initialized:
                    if self._inject_header:
                        self._inject_failed = True
                    elif body["output"].startswith(INJECT_FAILED):
                        self._inject_header = True
        elif event == "exited":
            if type(body.get("exitCode")) is int:
                self.exit_code = body["exitCode"]
        elif event == "terminated":
            self._ended("Exited")
        elif event == "breakpoint":
            self._breakpoint_changed(body.get("breakpoint") or {})
        elif event == "debugpySockets":
            self.sockets = list(body.get("sockets") or [])
        elif event == "pyvoyant/closed":
            self._connection_lost()
        self._signal.fire()

    async def _on_request(self, command: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if command == "startDebugging" and self.children and self.hub.on_child is not None:
            self.hub.on_child(self, dict(arguments.get("configuration") or {}))
            return {}
        raise DapError(f"'{command}' is not supported by this client.")

    def _alive(self) -> bool:
        if self.session is None or self.pid is None:
            return False
        return self.hub.procfs.start_ticks(self.pid) == self.session.start_ticks

    def _connection_lost(self) -> None:
        if self._closing or self.state in ("Exited", "Faulted"):
            return
        if self._alive():
            self.message = "The connection to the debugger ended while the process kept running."
            self._ended("Faulted")
        else:
            self._ended("Exited")
        # The adapter may still run (a message it sent was refused): it is of no use now.
        self._spawn(self.close(terminate=False, reason="lost"))

    def _ended(self, state: str) -> None:
        if self._closing or self.state in ("Exited", "Faulted"):
            return
        self._stop_token += 1
        self.state = state
        self.stop = None
        self._invalidate()
        self._announce()

    def _breakpoint_changed(self, changed: dict[str, Any]) -> None:
        for breakpoint in self.breakpoints.values():
            if breakpoint.dap_id is not None and breakpoint.dap_id == changed.get("id"):
                breakpoint.verified = bool(changed.get("verified"))
                if breakpoint.function_name is None and type(changed.get("line")) is int:
                    breakpoint.line = changed["line"]

    async def _settle_stop(self, body: dict[str, Any], token: int) -> None:
        thread = body.get("threadId")
        top: dict[str, Any] = {}
        with contextlib.suppress(DapError, ToolFailure):
            frames = await self._request(
                "stackTrace", {"threadId": thread, "startFrame": 0, "levels": 1}, check=False
            )
            top = (frames.get("stackFrames") or [{}])[0]
        if token != self._stop_token or self.state in ("Exited", "Faulted"):
            return  # resumed or ended meanwhile: this stop is no longer true
        stop = {
            "file": (top.get("source") or {}).get("path"),
            "line": top.get("line"),
            "reason": _pascal(body.get("reason")),
            "threadId": thread,
        }
        self.state, self.stop = "Stopped", {key: value for key, value in stop.items() if value is not None}
        if self.session is not None:
            self.session.last_stopped = self.hub.next_order()
        self._announce()

    def _announce(self) -> None:
        """A stop or an end happened: a waiting continue or step gets it, otherwise wait_for_any_stop."""
        self._event_seq += 1
        # A later event replaces an earlier one; a resume clears it (no longer true).
        self.unclaimed = None if self._waiting else self.hub.next_order()
        self._signal.fire()
        self.hub.signal.fire()

    def _invalidate(self) -> None:
        self._generation += 1
        self._frames.clear()
        self._refs.clear()
        self._threads = None
        self._variables.clear()

    def _resumed(self) -> None:
        self._stop_token += 1
        self.state, self.stop = "Running", None
        self.unclaimed = None
        self._invalidate()

    # -- starting ----------------------------------------------------------------------------

    def _start_request(self, command: str, arguments: dict[str, Any]) -> asyncio.Future[dict[str, Any]]:
        """launch or attach. debugpy answers it only once the target runs, after the
        configuration phase, or with its refusal; either answer wakes the waits below."""
        assert self._conn is not None
        started = self._conn.send(command, arguments)
        started.add_done_callback(lambda _: self._signal.fire())
        return started

    async def _configure(self, started: asyncio.Future[dict[str, Any]], timeout: float) -> None:
        """The configuration phase: breakpoints first, then the target may run."""
        assert self._conn is not None
        try:
            await self._wait(lambda: self._initialized or started.done() or self._inject_failed, timeout)
        except TimeoutError:
            raise ToolFailure(f"The debugger did not become ready within {timeout:.0f} s.") from None
        if self._inject_failed:
            raise ToolFailure(self._injection_failure())
        if not self._initialized:
            try:
                await started
            except DapError as error:
                raise ToolFailure(f"The debugger refused to start: {error}") from None
            raise ToolFailure("The debugger started without asking for its configuration.")
        if self.kind == "attach":
            # NOTE: a child started between the injection and this request still waits forever.
            await self._ask("evaluate", {"expression": LEAVE_CHILDREN_ALONE, "context": "repl"}, check=False)
        for file in sorted({b.file for b in self.breakpoints.values() if b.file is not None}):
            await self._sync_file(file)
        if any(b.function_name is not None for b in self.breakpoints.values()):
            await self._sync_functions()
        if self.exception_filters:
            await self._ask("setExceptionBreakpoints", {"filters": list(self.exception_filters)}, check=False)
        await self._ask("configurationDone", check=False)
        try:
            async with asyncio.timeout(timeout):
                await asyncio.shield(started)
        except TimeoutError:
            raise ToolFailure(f"The debugger did not finish starting within {timeout:.0f} s.") from None
        except DapError as error:
            raise ToolFailure(f"The debugger refused to start: {error}") from None

    async def launch(self, timeout: float) -> None:
        """Starts the program under the debugger and returns with it stopped at its entry.

        The process is held there so that its session can be bound to its pid and start
        time while it certainly exists; release_entry lets it run when the caller did not
        ask to stop at entry. On failure everything started is ended before the error is
        raised, with the end of the program's output when it ran at all.
        """
        assert self.spec is not None
        self._waiting += 1  # the entry stop is this call's, not an event for wait_for_any_stop
        try:
            await self._start_adapter(own_interpreter(), isolated=False)
            started = self._start_request("launch", self.spec.configuration(self.children))
            await self._configure(started, timeout)
            try:
                await self._wait(lambda: self.state in ("Stopped", "Exited", "Faulted"), timeout)
            except TimeoutError:
                raise ToolFailure(
                    f"The program did not reach its first line within {timeout:.0f} s."
                ) from None
            if self.state != "Stopped" or self.pid is None:
                code = f" with exit code {self.exit_code}" if self.exit_code is not None else ""
                text, _ = self.output.tail(2000)
                shown = f" The end of its output:\n{text}" if text.strip() else " It wrote no output."
                raise ToolFailure(f"The program ended before it started running{code}.{shown}")
            # The session is bound to the process the debugger runs in. debugpy names the
            # process it started, which is not that one when `python` starts the interpreter
            # as a child: a venv's python.exe on Windows does. The debugger itself knows, but
            # gives its pid as it sees it: across a pid namespace (`python` running
            # `docker exec`) that number names another process here. So it is taken only
            # for a process below the one debugpy started.
            process = (await self._ask("pydevdSystemInfo")).get("process")
            pid = process.get("pid") if isinstance(process, dict) else None
            if type(pid) is int and self.pid is not None and pid != self.pid:
                started = self.hub.procfs.start_ticks(self.pid)
                if started is not None and descends(self.hub.procfs, pid, self.pid, started):
                    self.pid = pid
        except BaseException:
            await self.close(terminate=True)
            raise
        finally:
            self._waiting -= 1

    async def release_entry(self) -> None:
        """Lets a process held at its entry run, without waiting for anything."""
        thread = await self.known_thread(None)
        self._resumed()
        await self._ask("continue", {"threadId": thread})

    async def attach(self, pid: int, start_ticks: int, python: str, timeout: float) -> bool:
        """Attaches to a running process. Returns False when ``timeout`` passed first: the
        attach then goes on in the background (``pending``). On any failure, and on
        cancellation, the adapter is closed before the error goes on."""
        self.pid = pid
        try:
            if self.hub.procfs.start_ticks(pid) != start_ticks:
                # The pid was checked against its start time; it now names another process.
                raise ToolFailure(f"Process {pid} ended while the attach was being prepared.")
            await self._start_adapter(python, isolated=True)
            started = self._start_request(
                "attach", {"name": "pyvoyant", "processId": pid, "justMyCode": False}
            )
            try:
                await self._wait(lambda: self._initialized or started.done() or self._inject_failed, timeout)
            except TimeoutError:
                self.pending = True
                self._spawn(self._finish_attach(started))
                return False
            await self._configure(started, START_SECONDS)
        except BaseException:
            await self.close(terminate=False)
            raise
        self._attached()
        return True

    def _attached(self) -> None:
        self.state = "Running"
        # What arrived so far is the adapter's account of the injection, not the target's
        # output (debugpy does not capture the output of a process it attached to).
        self.output.clear()

    def _injection_failure(self) -> str:
        # The adapter relays its injector's report (measured with debugpy 1.8.22).
        text, _ = self.output.tail(OUTPUT_LIMIT)
        why = []
        if (
            "Remote debugging is not enabled" in text
            or "Remote debugging support has not been compiled in" in text
        ):
            why.append(
                "The target has remote debugging switched off (-X disable-remote-debug, "
                "PYTHON_DISABLE_REMOTE_DEBUG, or a build without it), so sys.remote_exec refused."
            )
        if "gdb: not found" in text:
            why.append(
                "debugpy's other way in (before CPython 3.14 its only one) is gdb, which stops "
                "the target while it injects, and it is not installed here."
            )
        reason = " ".join(why) or "Its injector stopped with an error."
        return f"debugpy could not load its debugger into process {self.pid}. {reason}"

    async def _finish_attach(self, started: asyncio.Future[dict[str, Any]]) -> None:
        try:
            await self._configure(started, ATTACH_GIVE_UP_SECONDS + START_SECONDS)
            self._attached()
        except ToolFailure as failure:
            self.message = (
                f"The debugger never answered ({failure}). The session is observed only. The "
                "debugger's script may still run in the target later, when its main thread runs "
                "Python, and find nobody to talk to."
            )
            await self.close(terminate=False)
            if self.session is not None and self.session.debugger is self:
                self.session.debugger = None
                self.session.notice = self.message
        finally:
            self.pending = False
            self.hub.signal.fire()

    # -- ending ------------------------------------------------------------------------------

    async def close(self, *, terminate: bool, reason: str = "closed") -> None:
        """Detaches, or ends the process when ``terminate``; then stops and reaps the adapter.

        Every call still waiting on this debugger ends at once (``reason`` says why). It
        completes even when the calling tool was cancelled (a cancelled MCP request keeps
        cancelling every later await of its handler), and it may be called again: a later
        call only ends the process, when asked to.
        """
        self._closing = True
        self._epoch += 1
        self._gone = reason
        conn, process, tasks = self._conn, self._process, list(self._tasks)
        self._conn = self._process = None
        self._signal.fire()
        self.hub.signal.fire()
        with anyio.CancelScope(shield=True):
            # A debugger that never got configured cannot be asked to disconnect: the adapter
            # would only answer once its own wait for the target is over. A faulted one does
            # not answer at all.
            polite = self._initialized and not self.pending and self.state != "Faulted"
            if conn is not None and not conn.closed.is_set() and polite:
                with contextlib.suppress(DapError):
                    await conn.request(
                        "disconnect",
                        {"terminateDebuggee": terminate, "restart": False},
                        timeout=CLOSE_SECONDS,
                    )
            if process is not None:
                assert process.stdin is not None
                with contextlib.suppress(Exception):
                    process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), CLOSE_SECONDS if polite else 0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
            if terminate and self.pid is not None and self.session is not None:
                # debugpy was asked to end it; make sure, through a handle that cannot be reused.
                access.kill(self.pid, self.session.start_ticks)
            if conn is not None:
                await conn.close()
            for task in tasks:
                if task is not asyncio.current_task():
                    task.cancel()

    def reset_for_restart(self) -> None:
        self._closing = False
        self._initialized = False
        self.state, self.stop, self.exit_code, self.message, self.pid = "Starting", None, None, None, None
        self.unclaimed = None
        self.output.clear()
        self._invalidate()
        for breakpoint in self.breakpoints.values():
            breakpoint.verified, breakpoint.dap_id = False, None

    # -- breakpoints -------------------------------------------------------------------------

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def _sync_file(self, file: str) -> None:
        chosen = [b for b in self.breakpoints.values() if b.file == file]
        body = await self._ask(
            "setBreakpoints",
            {
                "source": {"path": file},
                "breakpoints": [b.request() for b in chosen],
                "lines": [b.line for b in chosen],
            },
            check=False,
        )
        for breakpoint, answer in zip(chosen, body.get("breakpoints") or [], strict=False):
            self._apply(breakpoint, answer)

    async def _sync_functions(self) -> None:
        chosen = [b for b in self.breakpoints.values() if b.function_name is not None]
        body = await self._ask(
            "setFunctionBreakpoints", {"breakpoints": [b.request() for b in chosen]}, check=False
        )
        for breakpoint, answer in zip(chosen, body.get("breakpoints") or [], strict=False):
            self._apply(breakpoint, answer)

    @staticmethod
    def _apply(breakpoint: Breakpoint, answer: dict[str, Any]) -> None:
        breakpoint.dap_id = answer.get("id") if type(answer.get("id")) is int else None
        breakpoint.verified = bool(answer.get("verified"))
        if breakpoint.function_name is None and type(answer.get("line")) is int:
            breakpoint.line = answer["line"]

    async def add_breakpoint(self, breakpoint: Breakpoint) -> Breakpoint:
        """Adds a breakpoint. While the process is gone it is kept for restart_debugging."""
        breakpoint.id = self._new_id()
        self.breakpoints[breakpoint.id] = breakpoint
        if self.live:
            try:
                if breakpoint.function_name is None:
                    assert breakpoint.file is not None
                    await self._sync_file(breakpoint.file)
                else:
                    await self._sync_functions()
            except BaseException:
                del self.breakpoints[breakpoint.id]
                raise
        return breakpoint

    async def remove_breakpoints(self, chosen: list[Breakpoint]) -> None:
        for breakpoint in chosen:
            del self.breakpoints[breakpoint.id]
        if not self.live:
            return
        for file in sorted({b.file for b in chosen if b.file is not None}):
            await self._sync_file(file)
        if any(b.function_name is not None for b in chosen):
            await self._sync_functions()

    async def set_exception_filters(self, filters: list[str]) -> None:
        if self.live:
            await self._ask("setExceptionBreakpoints", {"filters": list(filters)})
        self.exception_filters = list(filters)

    # -- execution ---------------------------------------------------------------------------

    async def known_thread(self, thread_id: int | None) -> int:
        """A thread id of the debugger: the one given, checked, or the thread of the last stop."""
        if thread_id is None:
            if self.stop and type(self.stop.get("threadId")) is int:
                return self.stop["threadId"]
            raise ToolFailure(f"{self.name} has no thread of a last stop: pass threadId (see get_threads).")
        if self._threads is None:
            await self.threads()
        assert self._threads is not None
        if thread_id not in self._threads:
            listed = ", ".join(str(t) for t in sorted(self._threads))
            raise ToolFailure(
                f"threadId {thread_id} is not one of the debugger's threads ({listed}). get_threads "
                "lists them; the osThreadId that get_stacks reports is a different number."
            )
        return thread_id

    async def resume(self, command: str, thread_id: int | None, timeout: float) -> dict[str, Any]:
        """continue or a step: resumes, then waits for the next stop, the end or the timeout."""
        # Only one resume is in flight per session: a second one finds the target running.
        self._require_stopped()
        thread = await self.known_thread(thread_id)
        self._require_stopped()  # checked again: another resume may have begun meanwhile
        self._waiting += 1
        try:
            start = self._event_seq
            before = (self.state, self.stop)
            self._resumed()
            try:
                await self._ask(command, {"threadId": thread})
            except ToolFailure:
                if self._event_seq == start and not self._closing:
                    self.state, self.stop = before
                raise
            try:
                await self._wait(lambda: self._event_seq > start, timeout)
            except TimeoutError:
                return {
                    "state": "Running",
                    "message": f"Still running after {timeout * 1000:.0f} ms. wait_for_any_stop waits "
                    "for the next stop; pause stops it now.",
                }
            return self.outcome()
        finally:
            self._waiting -= 1

    async def pause(self) -> None:
        self._require_debugger()
        if self.state != "Running":
            raise ToolFailure(f"{self.name} is not running: there is nothing to pause.")
        threads = (await self._ask("threads")).get("threads") or []
        ids = [t.get("id") for t in threads if type(t.get("id")) is int]
        if not ids:
            raise ToolFailure(f"The debugger of {self.name} reports no thread to pause.")
        await self._ask("pause", {"threadId": ids[0]})

    # -- inspection --------------------------------------------------------------------------

    async def threads(self) -> list[dict[str, Any]]:
        self._require_stopped()
        generation = self._generation
        threads = (await self._ask("threads")).get("threads") or []
        self._still(generation)
        shown = [{"id": t["id"], "name": t.get("name")} for t in threads if type(t.get("id")) is int]
        self._threads = {t["id"] for t in shown}
        return shown

    async def callstack(self, thread_id: int | None, start: int, levels: int) -> list[dict[str, Any]]:
        self._require_stopped()
        generation = self._generation
        thread = await self.known_thread(thread_id)
        frames = (
            await self._ask("stackTrace", {"threadId": thread, "startFrame": start, "levels": levels})
        ).get("stackFrames") or []
        self._still(generation)
        shown = []
        for frame in frames:
            if type(frame.get("id")) is not int:
                continue
            self._frames.add(frame["id"])
            entry = {
                "id": frame["id"],
                "function": frame.get("name"),
                "file": (frame.get("source") or {}).get("path"),
                "line": frame.get("line"),
            }
            shown.append({key: value for key, value in entry.items() if value is not None})
        return shown

    def _check_frame(self, frame_id: int) -> None:
        if frame_id not in self._frames:
            raise ToolFailure(
                f"frameId {frame_id} is not valid now: a frame id lasts until the target resumes. "
                "Call get_callstack again for fresh ones."
            )

    def _remember(self, reference: Any) -> None:
        if type(reference) is int and reference > 0:
            self._refs.add(reference)

    async def scopes(self, frame_id: int) -> list[dict[str, Any]]:
        self._require_stopped()
        self._check_frame(frame_id)
        generation = self._generation
        scopes = (await self._ask("scopes", {"frameId": frame_id})).get("scopes") or []
        self._still(generation)
        shown = []
        for scope in scopes:
            self._remember(scope.get("variablesReference"))
            shown.append(
                {"name": scope.get("name"), "variablesReference": scope.get("variablesReference", 0)}
            )
        return shown

    async def variables(self, reference: int) -> list[dict[str, Any]]:
        """Every child debugpy returns for ``reference``, paged here.

        Kept to serve the later pages, until the target resumes or an evaluate may have
        changed its values.
        """
        self._require_stopped()
        if reference not in self._refs:
            raise ToolFailure(
                f"variablesReference {reference} is not valid now: a reference lasts until the "
                "target resumes. Get a fresh one from get_scopes, get_variables or evaluate."
            )
        if reference in self._variables:
            return self._variables[reference]
        generation, values = self._generation, self._values
        found = (await self._ask("variables", {"variablesReference": reference})).get("variables") or []
        self._still(generation)
        shown = []
        for variable in found:
            self._remember(variable.get("variablesReference"))
            entry = {
                "name": variable.get("name"),
                "value": variable.get("value"),
                "type": variable.get("type"),
                "variablesReference": variable.get("variablesReference", 0),
            }
            shown.append({key: value for key, value in entry.items() if value is not None})
        if values == self._values:
            self._variables[reference] = shown
        return shown

    async def top_frame(self) -> int:
        thread = await self.known_thread(None)
        frames = await self.callstack(thread, 0, 1)
        if not frames:
            raise ToolFailure(f"The stopped thread of {self.name} has no frame to evaluate in: pass frameId.")
        return frames[0]["id"]

    def _values_changed(self) -> None:
        """Code ran in the stopped target: values read before may be out of date."""
        self._values += 1
        self._variables.clear()

    async def evaluate(self, expression: str, frame_id: int | None, context: str) -> dict[str, Any]:
        self._require_stopped()
        generation = self._generation
        if frame_id is None:
            frame_id = await self.top_frame()
        self._check_frame(frame_id)
        self._values_changed()
        try:
            body = await self._request(
                "evaluate", {"expression": expression, "frameId": frame_id, "context": context}
            )
        except DapError as error:
            # The expression's own failure, as the debugger reports it: a result, not an error
            # of the tool (its text is the target's, and may hold values).
            return {"error": str(error)}
        finally:
            self._values_changed()
        self._still(generation)
        self._remember(body.get("variablesReference"))
        result = body.get("result")
        shown: dict[str, Any] = {
            "result": result,
            "type": body.get("type"),
            "variablesReference": body.get("variablesReference", 0),
        }
        if isinstance(result, str) and len(result) > RESULT_CHARS:
            shown["result"], shown["truncated"] = result[:RESULT_CHARS], True
        return {key: value for key, value in shown.items() if value is not None}

    async def exception_info(self, thread_id: int | None) -> dict[str, Any] | None:
        self._require_stopped()
        generation = self._generation
        thread = await self.known_thread(thread_id)
        if not self.stop or self.stop.get("reason") != "Exception" or self.stop.get("threadId") != thread:
            return None
        body = await self._ask("exceptionInfo", {"threadId": thread})
        self._still(generation)
        details = body.get("details") or {}
        type_name = str(details.get("typeName") or body.get("exceptionId") or "")
        shown: dict[str, Any] = {
            # debugpy appends "(note: ... paused at: <frame>)" to the name of an uncaught one.
            "typeName": type_name.split("(note:")[0].strip() or None,
            "description": body.get("description"),
        }
        kept = {
            k: details[k]
            for k in ("fullTypeName", "message", "stackTrace")
            if isinstance(details.get(k), str)
        }
        if kept:
            shown["details"] = kept
        return {key: value for key, value in shown.items() if value is not None}
