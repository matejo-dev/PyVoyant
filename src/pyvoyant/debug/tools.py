"""The tools of the debug profile (docs/tool-contract.md, "Debug profile").

Registered only when the server starts with ``--profile debug``; the observe profile
never imports this module.
"""

import asyncio
import contextlib
import copy
import logging
import os
import re
import shutil
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Any, Literal

import anyio
from mcp.server.mcpserver import MCPServer
from pydantic import Field

from pyvoyant.debug import access
from pyvoyant.debug.engine import (
    MIN_TARGET_PYTHON,
    OUTPUT_LIMIT,
    START_SECONDS,
    Breakpoint,
    Debugger,
    Hub,
    LaunchSpec,
    debugpy_home,
    injection_tool_missing,
    until,
)
from pyvoyant.debug.lines import choose_line, resolve_file
from pyvoyant.errors import ToolFailure
from pyvoyant.host import WINDOWS
from pyvoyant.paging import page
from pyvoyant.procfs import descends as below
from pyvoyant.server import SessionId, _fit, _hints, _tool
from pyvoyant.sessions import Session, SessionManager

log = logging.getLogger("pyvoyant.debug")

MAX_WAIT_MS = 3_600_000
VERSION_SECONDS = 10.0
# On Windows "python3" may name the Microsoft Store's installer stub, not an interpreter.
DEFAULT_PYTHON = "python" if WINDOWS else "python3"

CLOSE_SESSION = (
    "Ends a session. A process the server launched (debug_launch, debug_test) is killed; one it "
    "attached to keeps running, and its debugger is detached. terminate=true also ends an "
    "attached or observed process; terminate=false is refused for a launched one, because "
    "debugpy always ends a process it launched. Its probes are removed after the debugger is "
    "detached; the result names any that could not be removed yet."
)
TERMINATE = (
    "true: end the process even if the server only attached to it. false: keep it running "
    "(refused for a launched process). Omitted: the default described above."
)

ThreadId = Annotated[
    int | None,
    Field(
        description="The debugger's thread id (from a stop or get_threads), not the osThreadId of "
        "get_stacks. Omitted: the thread of the last stop."
    ),
]
TimeoutMs = Annotated[int, Field(description="How long to wait, in milliseconds. A timeout is a result.")]


def require_debugpy() -> None:
    if debugpy_home() is None:
        raise ValueError(
            "the debug profile needs debugpy, which is not installed: install pyvoyant[debug] "
            "(or requirements-debug.txt)"
        )


def _version(text: str | None) -> tuple[int, ...]:
    """(major, minor) from a version such as 3.12.8; empty when there is none."""
    match = re.match(r"(\d+)\.(\d+)", text or "")
    return (int(match[1]), int(match[2])) if match else ()


def _attach_obstacle(session: Session) -> str | None:
    """Why attaching cannot work with the target's CPython, when its version is known."""
    version = _version(session.python_version)
    if not version:
        return None  # unknown: the attempt itself reports a failure at once
    if version < MIN_TARGET_PYTHON:
        return (
            f"debug_attach is refused: process {session.pid} runs CPython {session.python_version}, "
            f"and debugpy runs on {'.'.join(map(str, MIN_TARGET_PYTHON))} or later. The observe "
            "tools still work."
        )
    if version >= (3, 14) or not injection_tool_missing():
        return None
    return (
        f"debug_attach is refused: process {session.pid} runs CPython {session.python_version}. "
        "Before 3.14 debugpy injects its debugger with gdb or lldb, which stop the target while "
        "they inject, and neither is installed next to the server. Use debug_launch."
    )


def capability(session: Session) -> dict[str, Any]:
    """capabilities.debugger in the debug profile, checked without touching the process."""
    if session.debugger is not None and not session.debugger.pending:
        return {"available": True}
    reason = access.attach_refusal(session.pid)
    if reason is None:
        try:
            access.target_interpreter(session.pid)
        except ValueError as error:
            reason = f"debug_attach is refused: process {session.pid} {error}."
    reason = reason or _attach_obstacle(session)
    return {"available": True} if reason is None else {"available": False, "reason": reason}


def lifespan(
    sessions: SessionManager, hub: Hub
) -> Callable[[MCPServer], contextlib.AbstractAsyncContextManager[None]]:
    """When the server stops, every session ends as close_session would end it.

    That covers a server that is told to stop. A server that dies (a signal) takes its
    adapters with it through the kernel: see engine.ADAPTER_BOOTSTRAP.
    """

    @contextlib.asynccontextmanager
    async def run(_server: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            with anyio.CancelScope(shield=True):
                await hub.shutdown()
                await sessions.close_all()

    return run


def _seconds(milliseconds: int, name: str = "timeoutMs") -> float:
    if not 0 <= milliseconds <= MAX_WAIT_MS:
        raise ToolFailure(f"{name} must be between 0 and {MAX_WAIT_MS}, got {milliseconds}.")
    return milliseconds / 1000


def _directory(path: str | None, default: str) -> str:
    chosen = os.path.abspath(path if path else default)
    if not os.path.isdir(chosen):
        raise ToolFailure(f"cwd {chosen} is not a directory.")
    return chosen


def _interpreter(python: str | None, cwd: str) -> str:
    """The interpreter to run: a path (relative ones from cwd), or a name looked up on PATH."""
    name = python or DEFAULT_PYTHON
    if os.sep in name or (os.altsep and os.altsep in name):
        found = os.path.join(cwd, name) if not os.path.isabs(name) else name
        if not (os.path.isfile(found) and os.access(found, os.X_OK)):
            found = None
    else:
        found = shutil.which(name)
    if not found:
        raise ToolFailure(
            f"The interpreter {name} was not found: pass python as a path to the interpreter to run."
        )
    return os.path.abspath(found)


async def _check_interpreter(python: str) -> None:
    """Refuses what is not a Python debugpy can run: debugpy itself would wait a minute for it."""
    try:
        process = await asyncio.create_subprocess_exec(
            python,
            "-I",
            "-c",
            "import sys; print('%d.%d' % sys.version_info[:2])",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as error:
        raise ToolFailure(f"The interpreter {python} cannot be run: {error.strerror}.") from None
    try:
        async with asyncio.timeout(VERSION_SECONDS):
            printed, _ = await process.communicate()
    except TimeoutError:
        process.kill()
        printed, _ = await process.communicate()
    version = printed.decode("ascii", "replace").strip()
    if process.returncode != 0 or _version(version) < MIN_TARGET_PYTHON:
        raise ToolFailure(
            f"{python} is not a Python interpreter debugpy can run (CPython "
            f"{'.'.join(map(str, MIN_TARGET_PYTHON))} or later): asked for its version, it "
            f"answered {version or 'nothing'!r}{'' if process.returncode == 0 else ' and failed'}."
        )


def _environment(env: dict[str, str] | None) -> dict[str, str]:
    for key in env or {}:
        if not key or "=" in key or "\0" in key:
            raise ToolFailure(f"env has an invalid variable name: {key!r}.")
    return dict(env or {})


def _working_directory(session: Session, debugger: Debugger) -> str:
    """Where a relative breakpoint file is taken from: the launch's cwd, or the target's own.

    On Windows no documented call gives another process's cwd: the server's own is used."""
    if debugger.spec is not None:
        return debugger.spec.cwd
    if WINDOWS:
        return os.getcwd()
    try:
        return os.readlink(f"/proc/{session.pid}/cwd")
    except OSError:
        return os.getcwd()


def register(server: MCPServer, sessions: SessionManager, hub: Hub) -> None:
    procfs = hub.procfs

    def debugging(session_id: str | None) -> tuple[Session, Debugger]:
        session = sessions.get(session_id)
        if session.debugger is None:
            raise ToolFailure(
                f"Session '{session.session_id}' has no debugger: it is observed only. "
                "debug_attach attaches one; debug_launch starts a program under it."
            )
        return session, session.debugger

    def link(session: Session, debugger: Debugger) -> None:
        """Gives the session its debugger. A stop the debugger already holds was signalled
        when no session showed it yet: whoever waits for a stop looks again now."""
        session.debugger, debugger.session = debugger, session
        hub.signal.fire()

    async def bind(debugger: Debugger) -> Session:
        """The session of a process held at its entry; then lets it run unless asked to stop there."""
        assert debugger.pid is not None and debugger.spec is not None
        try:
            session = await sessions.open(debugger.pid)
        except BaseException:
            await debugger.close(terminate=True)
            raise
        link(session, debugger)
        session.capabilities["debugger"] = capability(session)  # its debugger is there now
        if debugger.spec.stop_at_entry:
            session.last_stopped = hub.next_order()
            return session
        try:
            await debugger.release_entry()
        except BaseException:
            await sessions.close(session.session_id, True)
            raise
        return session

    async def launch(spec: LaunchSpec, timeout: float) -> dict[str, Any]:
        await _check_interpreter(spec.python)
        debugger = Debugger(hub, "launch", spec=spec, children=hub.children)
        await debugger.launch(timeout)
        session = await bind(debugger)
        return session.info(with_capabilities=True)

    # -- lifecycle -------------------------------------------------------------------------

    @server.tool(annotations=_hints("Launch under the debugger"), structured_output=False)
    @_tool
    async def debug_launch(
        program: Annotated[str | None, Field(description="Path to the .py file to run.")] = None,
        module: Annotated[str | None, Field(description="A module to run, as with python -m.")] = None,
        args: Annotated[list[str] | None, Field(description="Arguments for the program.")] = None,
        cwd: Annotated[
            str | None,
            Field(description="Working directory. Default: the program's folder, or the server's."),
        ] = None,
        env: Annotated[dict[str, str] | None, Field(description="Environment variables to set.")] = None,
        python: Annotated[
            str | None,
            Field(
                description="CPython 3.10+: a path (relative to cwd) or a name on PATH. "
                "Default: python3 (python on Windows)."
            ),
        ] = None,
        stopAtEntry: Annotated[
            bool, Field(description="Stop before the first line, to set breakpoints first.")
        ] = False,
    ) -> dict[str, Any]:
        """Starts a Python program under the debugger: a new session with mode Debug.

        Pass program or module. Without stopAtEntry a short program can finish before the
        first breakpoint is set. The program's stdout and stderr are kept (get_output). A
        failed launch leaves no session behind.
        """
        if (program is None) == (module is None):
            raise ToolFailure("Pass exactly one of program (a .py path) or module (as for python -m).")
        if module is not None and not module.strip():
            raise ToolFailure("module is empty.")
        if program is not None:
            path = program if os.path.isabs(program) else os.path.join(cwd or os.getcwd(), program)
            if not os.path.isfile(path):
                raise ToolFailure(f"There is no file {os.path.abspath(path)} to run.")
            program = os.path.abspath(path)
        directory = _directory(cwd, os.path.dirname(program) if program else os.getcwd())
        spec = LaunchSpec(
            python=_interpreter(python, directory),
            cwd=directory,
            program=program,
            module=module,
            args=list(args or []),
            env=_environment(env),
            stop_at_entry=stopAtEntry,
        )
        return await launch(spec, START_SECONDS)

    @server.tool(annotations=_hints("Attach the debugger"), structured_output=False)
    @_tool
    async def debug_attach(
        pid: Annotated[int, Field(description="The process id, as list_processes reports it.")],
        timeoutMs: TimeoutMs = 10000,
    ) -> dict[str, Any]:
        """Attaches the debugger to a running Python process.

        Creates its session, or turns its Observe session into a Debug one. Refused unless
        the process runs as this server's user, in its filesystem view and network
        namespace (capabilities.debugger says so beforehand). If the target's main thread
        does not run Python within timeoutMs, the session comes back with debuggerPending:
        the attach completes by itself when it does, or the session stays observed with a
        message. Detaching later leaves the process running.
        """
        timeout = _seconds(timeoutMs)
        # The checks below read /proc/<pid>. The attach checks this start time again right
        # before its adapter starts, so that a pid reused meanwhile is not attached to unchecked.
        ticks = procfs.start_ticks(pid)
        if ticks is None:
            raise ToolFailure(
                f"There is no process {pid}. Use list_processes to see the ones this server can see."
            )
        refusal = access.attach_refusal(pid)
        if refusal:
            raise ToolFailure(refusal)
        try:
            python = access.target_interpreter(pid)
        except ValueError as error:
            raise ToolFailure(f"debug_attach is refused: process {pid} {error}.") from None
        session = await sessions.open(pid)
        if session.debugger is not None:
            return session.info(with_capabilities=True)
        obstacle = _attach_obstacle(session)
        if obstacle:
            raise ToolFailure(obstacle)
        waiting = sessions.probe_script_waiting(session)
        if waiting:
            # The target holds one script waiting to run, and the debugger's would replace the
            # probe loader (docs/tool-contract.md, "Observe tools in a debug session").
            raise ToolFailure(
                f"debug_attach is refused for now in session '{session.session_id}': {waiting}. It runs "
                "the next time the target's main thread runs Python; attach after that "
                "(list_probes shows no probe Pending or Removing)."
            )
        debugger = Debugger(hub, "attach")
        link(session, debugger)
        session.notice = None
        try:
            await debugger.attach(pid, ticks, python, timeout)  # closes its adapter on any failure
        except BaseException:
            session.debugger = None
            raise
        session.capabilities["debugger"] = {"available": True}
        return session.info(with_capabilities=True)

    @server.tool(annotations=_hints("Debug a test"), structured_output=False)
    @_tool
    async def debug_test(
        target: Annotated[str, Field(description="A pytest node id or path, e.g. tests/test_a.py::test_b.")],
        args: Annotated[list[str] | None, Field(description="More pytest arguments.")] = None,
        cwd: Annotated[str | None, Field(description="Working directory. Default: the server's.")] = None,
        python: Annotated[
            str | None,
            Field(
                description="CPython 3.10+ that has pytest, as for debug_launch. "
                "Default: python3 (python on Windows)."
            ),
        ] = None,
        timeoutMs: Annotated[
            int, Field(description="How long the run may take to reach its first line, in milliseconds.")
        ] = 120000,
    ) -> dict[str, Any]:
        """Runs pytest under the debugger and returns its session stopped at entry.

        Set breakpoints in the code under test, then continue. Fails at once, with the end
        of the output, if the run ends before the debugger holds it. Tests run one at a
        time: parallel runs (pytest-xdist) are switched off.
        """
        if not target.strip():
            raise ToolFailure("target is empty: pass a pytest node id or path.")
        timeout = _seconds(timeoutMs)
        directory = _directory(cwd, os.getcwd())
        spec = LaunchSpec(
            python=_interpreter(python, directory),
            cwd=directory,
            module="pytest",
            args=[target, "-p", "no:xdist", *(args or [])],
            stop_at_entry=True,
        )
        return await launch(spec, timeout)

    @server.tool(
        annotations=_hints("Restart debugging", destructive=True),
        name="restart_debugging",
        structured_output=False,
    )
    @_tool
    async def restart_debugging(sessionId: SessionId = None) -> dict[str, Any]:
        """Ends a launched process and starts it again with the same program, arguments and env.

        Keeps the session id and the breakpoints; pid and startedAt are new, and the
        output buffer starts empty. If the relaunch fails, the session is left Exited.
        """
        session, debugger = debugging(sessionId)
        if debugger.kind != "launch" or debugger.spec is None:
            raise ToolFailure(
                f"Session '{session.session_id}' was not launched by this server: only debug_launch and "
                "debug_test sessions can be restarted."
            )
        await debugger.close(terminate=True, reason="restarted")
        debugger.reset_for_restart()
        debugger.children = hub.children  # set_auto_attach as it is now, not as it was
        try:
            await debugger.launch(START_SECONDS)
            await sessions.rebind(session, debugger.pid)  # type: ignore[arg-type]
            if debugger.spec.stop_at_entry:
                session.last_stopped = hub.next_order()
            else:
                await debugger.release_entry()
        except BaseException as failure:  # cancellation too: nothing is left half started
            await debugger.close(terminate=True)
            debugger.state = "Exited"
            session.state = "Exited"
            if isinstance(failure, ToolFailure):
                raise ToolFailure(f"The relaunch failed and the session is left Exited: {failure}") from None
            raise
        return session.info(with_capabilities=True)

    @server.tool(
        annotations=_hints("Auto-attach to child processes", idempotent=True), structured_output=False
    )
    @_tool
    async def set_auto_attach(
        enabled: Annotated[bool, Field(description="true: debug child processes as sessions of their own.")],
    ) -> str:
        """Makes child processes of processes launched FROM NOW ON sessions of their own. Off by default.

        Applies to debug_launch, debug_test and restart_debugging called afterwards. Not for
        processes reached with debug_attach: debugpy does not report their children.
        A session started while it is on has a debugpy adapter that listens on a loopback
        port any local process can connect to, without authentication, until that session
        is closed or restarted with it off: turning it off does not close those ports.
        Turning it on is refused unless the server was started with --allow-auto-attach.
        """
        if enabled and not hub.allow_children:
            raise ToolFailure(
                "Auto-attach is not allowed by this server: it makes debugpy listen on a loopback "
                "port that any local process can connect to without authentication. Whoever starts "
                "the server can allow it with --allow-auto-attach."
            )
        hub.children = enabled
        return "on" if enabled else "off"

    @server.tool(annotations=_hints("Get output", read_only=True), structured_output=False)
    @_tool
    async def get_output(
        maxChars: Annotated[int, Field(description="At most this many characters, the most recent.")] = 10000,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """The most recent stdout and stderr of a launched process (64 KiB kept), its state and exit code."""
        if not 1 <= maxChars <= OUTPUT_LIMIT:
            raise ToolFailure(f"maxChars must be between 1 and {OUTPUT_LIMIT}, got {maxChars}.")
        session, debugger = debugging(sessionId)
        text, truncated = debugger.output.tail(maxChars)
        result: dict[str, Any] = {"text": text, "truncated": truncated}
        shown = session.info(with_capabilities=False)
        result["state"] = shown["state"]
        if "exitCode" in shown:
            result["exitCode"] = shown["exitCode"]
        return result

    # -- breakpoints ---------------------------------------------------------------------------

    @server.tool(annotations=_hints("Set a breakpoint"), structured_output=False)
    @_tool
    async def set_breakpoint(
        file: Annotated[str, Field(description="Source file: absolute, or relative to the target's cwd.")],
        content: Annotated[
            str | None, Field(description="The source text of the line (preferred over line).")
        ] = None,
        line: Annotated[
            int | None, Field(description="1-based line; with content, only picks among several matches.")
        ] = None,
        condition: Annotated[str | None, Field(description="Stop only when this expression is true.")] = None,
        hitCondition: Annotated[
            str | None, Field(description="Stop on these hits only, e.g. '>5' or '%3'.")
        ] = None,
        logMessage: Annotated[
            str | None, Field(description="Log this instead of stopping; {expressions} are evaluated.")
        ] = None,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """Sets a breakpoint on a line. Returns { id, verified, file, line }.

        Prefer content over line: it survives miscounts. The code need not be loaded yet.
        debugpy reports verified at once, even for a line it will never stop on: a stop says
        more than verified. condition, hitCondition and logMessage are expressions run in
        the target.
        """
        session, debugger = debugging(sessionId)
        path = resolve_file(file, _working_directory(session, debugger))
        chosen = choose_line(path, content, line)
        added = await debugger.add_breakpoint(
            Breakpoint(
                0,
                file=path,
                line=chosen,
                condition=condition,
                hit_condition=hitCondition,
                log_message=logMessage,
            )
        )
        return {"id": added.id, "verified": added.verified, "file": added.file, "line": added.line}

    @server.tool(annotations=_hints("Set a function breakpoint"), structured_output=False)
    @_tool
    async def set_function_breakpoint(
        functionName: Annotated[str, Field(description="A bare function name, such as price.")],
        condition: Annotated[str | None, Field(description="Stop only when this expression is true.")] = None,
        hitCondition: Annotated[str | None, Field(description="Stop on these hits only.")] = None,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """Stops in every function with this name. Returns { id, functionName }.

        There is no verified: the debugger accepts any name, so a mistyped one is only
        noticed by never stopping.
        """
        if not functionName.isidentifier():
            raise ToolFailure(f"functionName must be a bare name such as price, got {functionName!r}.")
        _, debugger = debugging(sessionId)
        added = await debugger.add_breakpoint(
            Breakpoint(0, function_name=functionName, condition=condition, hit_condition=hitCondition)
        )
        return {"id": added.id, "functionName": added.function_name}

    @server.tool(annotations=_hints("Set exception breakpoints", idempotent=True), structured_output=False)
    @_tool
    async def set_exception_breakpoints(
        filters: Annotated[
            list[Literal["raised", "uncaught", "userUnhandled"]],
            Field(description="When to stop on exceptions. An empty list disables them."),
        ],
        sessionId: SessionId = None,
    ) -> str:
        """Stops when an exception is raised, is not caught, or leaves user code uncaught."""
        _, debugger = debugging(sessionId)
        await debugger.set_exception_filters(list(dict.fromkeys(filters)))
        return "ok"

    @server.tool(annotations=_hints("List breakpoints", read_only=True), structured_output=False)
    @_tool
    async def list_breakpoints(sessionId: SessionId = None) -> list[dict[str, Any]]:
        """Every source and function breakpoint of the session."""
        _, debugger = debugging(sessionId)
        return [debugger.breakpoints[key].describe() for key in sorted(debugger.breakpoints)]

    @server.tool(annotations=_hints("Remove a breakpoint", idempotent=True), structured_output=False)
    @_tool
    async def remove_breakpoint(
        id: Annotated[int, Field(description="The id set_breakpoint or set_function_breakpoint returned.")],
        sessionId: SessionId = None,
    ) -> bool:
        """Removes a breakpoint of either kind. true if it existed."""
        _, debugger = debugging(sessionId)
        found = debugger.breakpoints.get(id)
        if found is None:
            return False
        await debugger.remove_breakpoints([found])
        return True

    @server.tool(annotations=_hints("Clear all breakpoints", idempotent=True), structured_output=False)
    @_tool
    async def clear_all_breakpoints(sessionId: SessionId = None) -> str:
        """Removes every source and function breakpoint of the session."""
        _, debugger = debugging(sessionId)
        chosen = list(debugger.breakpoints.values())
        await debugger.remove_breakpoints(chosen)
        return f"cleared {len(chosen)} breakpoint(s)"

    # -- execution -----------------------------------------------------------------------------

    @server.tool(name="continue", annotations=_hints("Continue"), structured_output=False)
    @_tool
    async def continue_(timeoutMs: TimeoutMs = 30000, sessionId: SessionId = None) -> dict[str, Any]:
        """Resumes every thread and waits for the next stop, the exit, or the timeout.

        Returns { state, stop?, exitCode?, message? }. state Running means the timeout
        passed first: wait_for_any_stop catches the stop later. Frame ids and variable
        references from before are no longer valid.
        """
        timeout = _seconds(timeoutMs)
        _, debugger = debugging(sessionId)
        return await debugger.resume("continue", None, timeout)

    def stepper(command: str, what: str) -> Callable[..., Any]:
        async def step(threadId: ThreadId = None, timeoutMs: TimeoutMs = 30000, sessionId: SessionId = None):
            timeout = _seconds(timeoutMs)
            _, debugger = debugging(sessionId)
            return await debugger.resume(command, threadId, timeout)

        step.__doc__ = f"""{what} Returns {{ state, stop?, exitCode?, message? }}.

        Waits for the step to finish, the exit or the timeout. Frame ids and variable
        references from before are no longer valid.
        """
        return step

    for name, command, title, what in (
        ("step_over", "next", "Step over", "Runs to the next line of this function, over calls."),
        ("step_into", "stepIn", "Step into", "Runs into the call on this line, or to the next line."),
        ("step_out", "stepOut", "Step out", "Runs until the current function returns."),
    ):
        handler = stepper(command, what)
        handler.__name__ = name
        server.tool(name=name, annotations=_hints(title), structured_output=False)(_tool(handler))

    @server.tool(annotations=_hints("Pause", idempotent=True), structured_output=False)
    @_tool
    async def pause(sessionId: SessionId = None) -> str:
        """Asks every thread to stop. Best-effort: a thread blocked outside Python stops only when it returns.

        Returns at once; the stop is reported by wait_for_any_stop.
        """
        _, debugger = debugging(sessionId)
        await debugger.pause()
        return "pausing"

    @server.tool(annotations=_hints("Wait for any stop"), structured_output=False)
    @_tool
    async def wait_for_any_stop(timeoutMs: TimeoutMs = 30000) -> dict[str, Any]:
        """Waits for the first session with a stop or an exit that no other call waited for.

        Returns { sessionId, state, stop?, exitCode?, message? }, or { timedOut: true }. A
        reported event is consumed; events that are no longer true are skipped.
        """
        timeout = _seconds(timeoutMs)
        found: list[Session] = []

        def pick() -> bool:
            unclaimed = [s for s in sessions.all() if s.debugger is not None and s.debugger.unclaimed]
            if unclaimed:
                found.append(min(unclaimed, key=lambda session: session.debugger.unclaimed))
            return bool(unclaimed)

        try:
            await until(hub.signal, pick, timeout)
        except TimeoutError:
            return {"timedOut": True}
        session = found[-1]
        session.debugger.unclaimed = None
        return {"sessionId": session.session_id, **session.debugger.outcome()}

    # -- inspection ----------------------------------------------------------------------------

    @server.tool(annotations=_hints("Get threads", read_only=True), structured_output=False)
    @_tool
    async def get_threads(sessionId: SessionId = None) -> list[dict[str, Any]]:
        """The debugger's threads { id, name }. The ids are the debugger's, not osThreadId."""
        _, debugger = debugging(sessionId)
        return await debugger.threads()

    @server.tool(annotations=_hints("Get call stack", read_only=True), structured_output=False)
    @_tool
    async def get_callstack(
        threadId: ThreadId = None,
        startFrame: Annotated[int, Field(description="Index of the first frame, innermost is 0.")] = 0,
        levels: Annotated[int, Field(description="How many frames (1-1000).")] = 20,
        sessionId: SessionId = None,
    ) -> list[dict[str, Any]]:
        """The frames of a stopped thread, innermost first: { id, function, file?, line? }.

        id is the frameId for get_scopes and evaluate, valid until the target resumes.
        """
        if startFrame < 0 or not 1 <= levels <= 1000:
            raise ToolFailure("startFrame must be 0 or greater and levels between 1 and 1000.")
        _, debugger = debugging(sessionId)
        return await debugger.callstack(threadId, startFrame, levels)

    @server.tool(annotations=_hints("Get scopes", read_only=True), structured_output=False)
    @_tool
    async def get_scopes(
        frameId: Annotated[int, Field(description="A frame id from get_callstack.")],
        sessionId: SessionId = None,
    ) -> list[dict[str, Any]]:
        """The scopes of a frame (locals, globals): { name, variablesReference }."""
        _, debugger = debugging(sessionId)
        return await debugger.scopes(frameId)

    # Not read-only: showing a value runs the target's own __repr__ and property getters.
    @server.tool(annotations=_hints("Get variables"), structured_output=False)
    @_tool
    async def get_variables(
        variablesReference: Annotated[
            int, Field(description="From get_scopes, from a variable, or from evaluate.")
        ],
        max: Annotated[int, Field(description="Variables per page (1-1000).")] = 100,
        offset: Annotated[int, Field(description="Position of the first variable.")] = 0,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """A page of { name, value, type, variablesReference }; expand a non-zero reference.

        Showing a value calls the target's own __repr__, and expanding an object calls its
        property getters: code of the target runs, and can change its state. The debugger
        returns only the first items of a large collection (100 of a list): reach later ones
        with evaluate and a slice, list(d)[500:] for a dict or a set.
        """
        _, debugger = debugging(sessionId)
        found = await debugger.variables(variablesReference)
        result = page(found, max, offset)
        del result["total"]  # the debugger cuts collections: what it returned is not the whole
        return _fit(result, offset, "this variable cannot be returned; use evaluate on a part of it")

    @server.tool(annotations=_hints("Evaluate", destructive=True), structured_output=False)
    @_tool
    async def evaluate(
        expression: Annotated[str, Field(description="A Python expression or statement.")],
        frameId: Annotated[int | None, Field(description="Frame to run in. Default: the top frame.")] = None,
        # No "clipboard": in that context debugpy does not shorten the value, and a value of
        # tens of megabytes jammed debugpy inside the target (measured).
        context: Annotated[
            Literal["repl", "watch", "hover"], Field(description="How the debugger treats it.")
        ] = "repl",
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """RUNS CODE IN THE TARGET: it can change its state. Returns { result, type, variablesReference }.

        When the expression itself fails, the result is { error } with the debugger's text.
        A result longer than 32768 characters is cut, with truncated: true; evaluate a
        slice for the rest. An expression that does not return within 30 s leaves the
        session Faulted (its debugger is closed).
        """
        if not expression.strip():
            raise ToolFailure("expression is empty.")
        _, debugger = debugging(sessionId)
        return await debugger.evaluate(expression, frameId, context)

    # Not read-only: the description runs the exception's own __str__.
    @server.tool(annotations=_hints("Get exception info"), structured_output=False)
    @_tool
    async def get_exception_info(
        threadId: ThreadId = None, sessionId: SessionId = None
    ) -> dict[str, Any] | None:
        """{ typeName, description, details? } when the thread is stopped on an exception, otherwise null.

        The debugger writes the description with the exception's own __str__: code of the
        target runs.
        """
        _, debugger = debugging(sessionId)
        return await debugger.exception_info(threadId)

    # -- child processes -------------------------------------------------------------------------

    def descends(pid: int, ancestor: Debugger) -> bool:
        """Whether ``pid`` is a process below the launched one. The report comes from a
        process that connected to the adapter with its token, and that token is on command
        lines other users can read: the session it asks for is one close_session kills."""
        if not ancestor._alive() or ancestor.session is None or ancestor.pid is None:
            return False
        return below(procfs, pid, ancestor.pid, ancestor.session.start_ticks)

    async def adopt(parent: Debugger, configuration: dict[str, Any]) -> None:
        child = Debugger(hub, "child", children=True)
        child.breakpoints = copy.deepcopy(parent.breakpoints)
        child.exception_filters = list(parent.exception_filters)
        child._next_id = max(child.breakpoints, default=0)
        pid = configuration.get("subProcessId")
        connect = configuration.get("connect") or {}
        try:
            if type(pid) is not int:
                raise ToolFailure("debugpy did not give the child process's pid")
            if not descends(pid, parent):
                raise ToolFailure(f"process {pid} is not a child of the launched process")
            await child.connect(str(connect.get("host")), int(connect.get("port")))
            await child._configure(child._start_request("attach", configuration), START_SECONDS)
            child.pid = pid
            if child.state == "Starting":
                child.state = "Running"
            session = await sessions.open(pid)
            link(session, child)
            session.capabilities["debugger"] = capability(session)
            if child.state == "Stopped":
                session.last_stopped = hub.next_order()
        except BaseException as failure:  # cancelled by the server's shutdown too
            await child.close(terminate=False)
            if not isinstance(failure, (ToolFailure, OSError, ValueError, TypeError)):
                raise
            log.warning("child process not debugged: %s", failure)

    hub.on_child = lambda parent, configuration: hub.spawn(adopt(parent, configuration))
