"""The MCP surface: which tools exist in a profile, and how results and errors look."""

import datetime
import functools
import inspect
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from pyvoyant import __version__, host, instructions
from pyvoyant.errors import ToolFailure
from pyvoyant.paging import MAX_PAGE, check_range, page
from pyvoyant.probes import MAX_WAIT_MS, ProbeManager
from pyvoyant.procfs import ProcFs
from pyvoyant.sessions import SessionManager
from pyvoyant.stacks import StackReader
from pyvoyant.tasks import TaskReader, group_by_stack, has_function
from pyvoyant.values import Redactor

RESULT_LIMIT_BYTES = 256 * 1024
log = logging.getLogger("pyvoyant")

SessionId = Annotated[
    str | None,
    Field(
        description="The session to act on. Optional with exactly one session open. With several: "
        "required in the observe profile; in the debug profile, omitted means the session that "
        "stopped most recently."
    ),
]


def _json(value: Any) -> str:
    # Text read from a target can hold lone surrogates, which no transport can encode:
    # they become "?" here, at the one place every result passes through.
    return json.dumps(value, ensure_ascii=False).encode("utf-8", "replace").decode("utf-8")


def _tool(function: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[str]]:
    """Turns a tool's value into JSON text and its failures into error results."""

    @functools.wraps(function)
    async def wrapper(*args: Any, **kwargs: Any) -> str:
        try:
            result = await function(*args, **kwargs)
        except ToolFailure as failure:
            raise ToolError(str(failure)) from None
        except Exception as error:
            # Not foreseen: a probable bug. The trace goes to the log, not to the caller.
            log.exception("unexpected error in %s", function.__name__)
            # Only the type: the exception's text may carry values read from the target.
            raise ToolError(
                f"Unexpected {type(error).__name__}: a probable bug of the server; its log has the details."
            ) from None
        return result if isinstance(result, str) else _json(result)

    # The docstring is the tool's description: drop the source indentation.
    wrapper.__doc__ = inspect.cleandoc(function.__doc__ or "")
    return wrapper


def _hints(title: str, *, read_only: bool = False, destructive: bool = False, idempotent: bool = False):
    return ToolAnnotations(
        title=title,
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=idempotent or read_only,
        open_world_hint=False,
    )


def _now() -> str:
    return datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _fit(result: dict[str, Any], offset: int, narrow: str) -> dict[str, Any]:
    """Cuts a page at a whole item so that its JSON stays within the result limit."""
    items = result["items"]
    budget = RESULT_LIMIT_BYTES - len(_json({**result, "items": []}).encode()) - 256  # room for paging fields
    kept = 0
    for item in items:
        budget -= len(_json(item).encode()) + 2
        if budget < 0:
            break
        kept += 1
    if kept == 0 and items:
        raise ToolFailure(
            f"One item alone is larger than the {RESULT_LIMIT_BYTES // 1024} KiB result limit; {narrow}."
        )
    if kept < len(items):
        del items[kept:]
        result["truncated"] = True
        result["nextOffset"] = offset + kept
    return result


def build_server(
    profile: str = "observe",
    *,
    procfs: ProcFs | None = None,
    stacks: StackReader | None = None,
    tasks: TaskReader | None = None,
    redaction: tuple[str, ...] = (),
    allow_command_lines: bool = False,
    allow_auto_attach: bool = False,
    probes: ProbeManager | None = None,
) -> MCPServer:
    """The server for one profile. Tools outside the profile are not registered at all.

    ``allow_auto_attach`` lets set_auto_attach turn on (debug profile only): it opens an
    unauthenticated port, so the person starting the server decides, not a tool call."""
    if profile not in ("observe", "debug"):
        raise ValueError(f"profile '{profile}' does not exist: choose observe or debug")
    if allow_auto_attach and profile != "debug":
        raise ValueError("--allow-auto-attach applies to the debug profile only")
    procfs = procfs or host.process_table()
    stacks = stacks or StackReader()
    tasks = tasks or TaskReader()
    debug = None
    if profile == "debug":
        # Imported only here: the observe profile never loads the debugger's code.
        from pyvoyant.debug import tools as debug

        debug.require_debugpy()
    redactor = Redactor(redaction)
    probes = probes or ProbeManager(procfs, redactor)
    sessions = SessionManager(profile, procfs, stacks, tasks, probes, debug.capability if debug else None)
    hub = debug.Hub(procfs, allow_children=allow_auto_attach) if debug else None
    playbook = instructions.DEBUG if debug else instructions.OBSERVE
    server = MCPServer(
        "pyvoyant",
        version=__version__,
        instructions=playbook,
        lifespan=debug.lifespan(sessions, hub) if debug and hub else None,
    )

    @server.tool(annotations=_hints("Get instructions", read_only=True), structured_output=False)
    @_tool
    async def get_instructions() -> str:
        """How to use this server: the typical loop, the order of the tools, the gotchas. Read it first."""
        return playbook

    @server.tool(annotations=_hints("List processes", read_only=True), structured_output=False)
    @_tool
    async def list_processes(
        pythonOnly: Annotated[
            bool, Field(description="Leave out the processes known not to be Python.")
        ] = True,
    ) -> list[dict[str, Any]]:
        """Lists the processes this server can see, to find the pid to attach to.

        isPython is decided from what a process has mapped, not from its name: on
        Windows a venv's python.exe is a launcher whose child is the interpreter, and
        only the child is Python. It is absent when this server is not allowed to look
        at the process (another user's without CAP_SYS_PTRACE; on Windows an elevated
        one): such a process is still listed, and attach will say what is missing.
        Processes Windows does not let this server open, as other users' usually are,
        are not listed. Command lines can contain secrets: they are included only if
        the server was started with the option that allows it.
        """
        found = []
        for pid in procfs.pids():
            process = procfs.read(pid)
            if process is None or (pythonOnly and process.is_python is False):
                continue
            entry: dict[str, Any] = {
                "pid": process.pid,
                "parentPid": process.parent_pid,
                "name": process.name,
                "isPython": process.is_python,
                "user": process.user,
            }
            if process.is_python is None:
                del entry["isPython"]  # this server may not look: unknown, not false
            if allow_command_lines and process.command_line:
                entry["commandLine"] = process.command_line
            found.append(entry)
        return found

    @server.tool(annotations=_hints("Attach", idempotent=True), structured_output=False)
    @_tool
    async def attach(
        pid: Annotated[int, Field(description="The process id, as list_processes reports it.")],
    ) -> dict[str, Any]:
        """Opens a session on a running Python process and reports what it supports.

        Does not touch the process: no pause, no injection. Read `capabilities` in the
        result before calling other tools. Calling it again for the same process returns
        the same session.
        """
        return await sessions.attach(pid)

    @server.tool(annotations=_hints("List sessions", read_only=True), structured_output=False)
    @_tool
    async def list_sessions() -> list[dict[str, Any]]:
        """Lists the open sessions, without their capabilities (use session_status for those)."""
        return sessions.list()

    @server.tool(annotations=_hints("Session status", read_only=True), structured_output=False)
    @_tool
    async def session_status(sessionId: SessionId = None) -> dict[str, Any]:
        """One session, with its capabilities checked again now. `state` is Exited once the process ended."""
        return await sessions.status(sessionId)

    @server.tool(
        annotations=_hints("Close session", destructive=True, idempotent=False),
        structured_output=False,
        description=debug.CLOSE_SESSION if debug else None,
    )
    @_tool
    async def close_session(
        sessionId: SessionId = None,
        terminate: Annotated[
            bool | None,
            Field(
                description=debug.TERMINATE
                if debug
                else "Not available in the observe profile: leave it out."
            ),
        ] = None,
    ) -> str:
        """Forgets a session and removes its probes. The process keeps running: this profile never ends one.

        Returns "closed", or names the probes that could not be removed yet and when
        they stop on their own.
        """
        return await sessions.close(sessionId, terminate)

    @server.tool(annotations=_hints("Get stacks", read_only=True), structured_output=False)
    @_tool
    async def get_stacks(
        locals: Annotated[
            bool, Field(description="Also return each frame's arguments and local variables.")
        ] = False,
        thread: Annotated[
            str | None, Field(description="Only the thread with this name or this osThreadId.")
        ] = None,
        maxFrames: Annotated[
            int | None,
            Field(description="Frames per thread, innermost first. Default 50, or 20 with locals."),
        ] = None,
        max: Annotated[int, Field(description="Threads per page (1-1000).")] = 200,
        offset: Annotated[int, Field(description="Position of the first thread, within this read.")] = 0,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """Reads every thread's Python stack from the target's memory, without stopping it.

        Works on a process that is completely stuck. Each call is a new read (`readAt`),
        so an offset is a position in that read only. A thread that is running can be
        seen mid-change; a blocked thread is stable. Values are rendered text and may be
        "<redacted>" by name.
        """
        check_range(max, offset)
        frames = maxFrames if maxFrames is not None else (20 if locals else 50)
        if not 1 <= frames <= 1000:
            raise ToolFailure(f"maxFrames must be between 1 and 1000, got {frames}.")
        session = sessions.running(sessionId)
        threads = await stacks.read(session.pid, with_locals=locals, max_frames=frames, redactor=redactor)
        read_at = (
            datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
        if thread is not None:
            threads = [t for t in threads if t.get("name") == thread or str(t.get("osThreadId")) == thread]
        result = _fit(
            page(threads, max, offset), offset, "call again with a lower maxFrames or without locals"
        )
        result["readAt"] = read_at
        return result

    @server.tool(annotations=_hints("List asyncio tasks", read_only=True), structured_output=False)
    @_tool
    async def list_tasks(
        max: Annotated[int, Field(description="Tasks per page (1-1000); groups with groupBy.")] = 500,
        offset: Annotated[
            int, Field(description="Position of the first task or group, within this read.")
        ] = 0,
        groupBy: Annotated[
            Literal["stack"] | None,
            Field(
                description="stack: one item per distinct coroutineStack, with count and sample "
                "taskIds, largest group first. For hundreds of tasks."
            ),
        ] = None,
        function: Annotated[
            str | None,
            Field(
                description="Only the tasks with a frame of this function in their coroutineStack: "
                "its name as listed (Lock.acquire) or its last part (acquire). With or without groupBy."
            ),
        ] = None,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """Reads the target's asyncio tasks from its memory, without stopping it. CPython 3.14+.

        Each task has its own chain of coroutines (innermost first) and the taskId of the
        tasks waiting for it, so the graph can be rebuilt from one page. Works while the
        event loop is blocked: get_stacks then shows what blocks it. Only the event loop
        on the MAIN thread is seen: an empty list does not mean the process has no tasks
        on other threads' loops. Each call is a new read (`readAt`); a taskId identifies
        a task within one read only.

        groupBy and function apply to the whole read before it is paged, so counts are
        exact for that read; tasksRead, tasksMatched and tasksInPage say what the page
        covers. Tasks of one group can wait for different things (two different locks).
        A group has no id: the same stack in two reads is a count, not the same tasks.
        """
        check_range(max, offset)
        if function is not None:
            _check_text("function", function, 300)
        session = sessions.running(sessionId)
        found = await tasks.read(session.pid, session.start_ticks, session.python_version)
        # Filter, then group, then order, then page, then cut to the result limit.
        matched = found if function is None else [task for task in found if has_function(task, function)]
        items = group_by_stack(matched) if groupBy == "stack" else matched
        result = page(items, max, offset)
        if function is not None or groupBy is not None:
            result["tasksRead"] = len(found)
        if function is not None:
            result["tasksMatched"] = len(matched)
        narrow = "this group cannot be returned" if groupBy else "this task cannot be returned"
        result = _fit(result, offset, narrow)
        if groupBy is not None:
            result["tasksInPage"] = sum(group["count"] for group in result["items"])
        result["readAt"] = _now()
        return result

    @server.tool(annotations=_hints("Set probe"), structured_output=False)
    @_tool
    async def set_probe(
        file: Annotated[
            str,
            Field(
                description="The source file as the target loaded it: its full path, or a suffix of "
                "whole path components (orders/api.py matches /srv/orders/api.py)."
            ),
        ],
        content: Annotated[
            str | None,
            Field(
                description="The source text of the line (preferred): compared, without surrounding "
                "spaces, with each line of the target's own copy of the file."
            ),
        ] = None,
        line: Annotated[
            int | None,
            Field(
                description="1-based line. Required without content; with content it only picks "
                "among matches."
            ),
        ] = None,
        maxCaptures: Annotated[int, Field(description="Captures before the probe ends (1-1000).")] = 20,
        intervalMs: Annotated[
            int, Field(description="Least time between two captures, at least 100.")
        ] = 1000,
        ttlMs: Annotated[
            int, Field(description="Lifetime: the probe ends on its own at expiresAt (at most 3600000).")
        ] = 300000,
        timeoutMs: Annotated[
            int, Field(description="How long to wait for the install; Pending is returned when it passes.")
        ] = 10000,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """Captures locals and stack just before a line executes, without suspending any thread.

        The install runs on the target's main thread the next time it executes Python
        code, so the result can be Pending (main thread blocked or idle) or Ended with
        Failed and the reason (file not loaded, several matching lines, ...). Every probe
        ends on its own at maxCaptures or expiresAt. Read the captures with get_captures.
        Nothing you pass runs in the target: there are no conditions or expressions.
        """
        _check_text("file", file, 4096)
        if content is not None:
            _check_text("content", content, 10_000)
            if not content.strip():
                raise ToolFailure("content must contain the text of the line, not only spaces.")
        elif line is None:
            raise ToolFailure("Pass content (the source text of the line) or line.")
        if line is not None and not 1 <= line <= 2**31:
            raise ToolFailure(f"line must be 1 or greater, got {line}.")
        _check_range("maxCaptures", maxCaptures, 1, 1000)
        _check_range("intervalMs", intervalMs, 100, 3_600_000)
        _check_range("ttlMs", ttlMs, 1, 3_600_000)
        _check_range("timeoutMs", timeoutMs, 0, MAX_WAIT_MS)
        session = await sessions.armable(sessionId)
        return await sessions.probes(session).set_probe(
            file, content, line, maxCaptures, intervalMs, ttlMs, timeoutMs
        )

    @server.tool(annotations=_hints("List probes", read_only=True), structured_output=False)
    @_tool
    async def list_probes(
        max: Annotated[int, Field(description="Probes per page (1-1000).")] = 200,
        offset: Annotated[int, Field(description="Position of the first probe, oldest first.")] = 0,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """The probes of a session, oldest first, including the ones that have ended (with
        endReason). A page, as every list: pass nextOffset as offset while truncated is true."""
        check_range(max, offset)
        session = sessions.get(sessionId)
        found = sessions.probes(session).listed()
        return _fit(page(found, max, offset), offset, "this probe cannot be returned")

    @server.tool(annotations=_hints("Get captures", read_only=True), structured_output=False)
    @_tool
    async def get_captures(
        probeId: Annotated[
            str | None, Field(description="One probe; omitted: every probe of the session.")
        ] = None,
        afterSeq: Annotated[int, Field(description="Return captures with a greater seq; pass nextSeq.")] = 0,
        max: Annotated[int, Field(description="Captures per call (1-1000).")] = 20,
        timeoutMs: Annotated[
            int, Field(description="With nothing new, wait this long for the first capture.")
        ] = 0,
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """Captures taken by probes, oldest first: locals (rendered without calling the target's code,
        redacted by name) and stack, innermost frame first.

        Pass nextSeq as the next afterSeq. `dropped` counts captures taken after afterSeq that
        are no longer held (the server keeps the latest 1000 per session). `ended` true means
        every probe asked about has ended and nothing more will arrive: stop asking.
        """
        if afterSeq < 0:
            raise ToolFailure(f"afterSeq must be 0 or greater, got {afterSeq}.")
        _check_range("max", max, 1, MAX_PAGE)
        _check_range("timeoutMs", timeoutMs, 0, MAX_WAIT_MS)
        session = sessions.get(sessionId)
        return await sessions.probes(session).captures(probeId, afterSeq, max, timeoutMs)

    @server.tool(annotations=_hints("Remove probe", idempotent=True), structured_output=False)
    @_tool
    async def remove_probe(
        probeId: Annotated[str, Field(description="The probe, as set_probe returned it.")],
        sessionId: SessionId = None,
    ) -> dict[str, Any]:
        """Stops a probe. Its captures stay readable until the session is closed.

        A Pending probe is withdrawn before it is installed. An armed one is stopped by
        the probe's own thread in the target; if that does not happen within 2 s the
        result is Removing, and the probe still ends on its own at its limits.
        """
        session = sessions.get(sessionId)
        sessions.check_not_stopped(session, "removed")
        return await sessions.probes(session).remove(probeId)

    if debug and hub:
        debug.register(server, sessions, hub)
    return server


def _check_range(name: str, value: int, low: int, high: int) -> None:
    if not low <= value <= high:
        raise ToolFailure(f"{name} must be between {low} and {high}, got {value}.")


def _check_text(name: str, value: str, limit: int) -> None:
    if not value or len(value) > limit or any(mark in value for mark in ("\0", "\n", "\r")):
        raise ToolFailure(f"{name} must be one line of text of 1 to {limit} characters.")
