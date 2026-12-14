"""Sessions: the server's handle on one target process (ADR-0004)."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pyvoyant.errors import ToolFailure
from pyvoyant.probes import ProbeManager, ProbeSession
from pyvoyant.procfs import ProcFs
from pyvoyant.stacks import StackReader
from pyvoyant.tasks import TaskReader
from pyvoyant.values import Redactor

log = logging.getLogger("pyvoyant")


@dataclass
class Session:
    session_id: str
    pid: int
    start_ticks: int
    user: str
    python_version: str | None = None
    state: str = "Running"
    capabilities: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Debug profile: the session's debugger (pyvoyant.debug.engine.Debugger), the order of
    # its most recent stop among all sessions, and a message about the debugger to show.
    debugger: Any = None
    last_stopped: int = 0
    notice: str | None = None
    # start_ticks as a wall-clock time, converted by the process table that read it.
    started_at: str | None = None

    def info(self, *, with_capabilities: bool) -> dict[str, Any]:
        info: dict[str, Any] = {"sessionId": self.session_id, "pid": self.pid}
        if self.started_at:
            info["startedAt"] = self.started_at
        debugger = self.debugger
        info["mode"] = "Debug" if debugger is not None and not debugger.pending else "Observe"
        info["state"] = self.state
        if debugger is not None:
            shown = debugger.describe()
            if self.state == "Exited" and shown.get("state") in ("Running", "Stopped"):
                # The process is gone, whatever the debugger last saw. (Starting: a restart.)
                shown.pop("state", None)
                shown.pop("stop", None)
            info.update(shown)
        if self.notice:
            info["message"] = self.notice
        info["python"] = {"version": self.python_version, "user": self.user}
        if self.python_version is None:
            del info["python"]["version"]  # known only once a read has worked
        if with_capabilities:
            info["capabilities"] = self.capabilities
        return info


class SessionManager:
    def __init__(
        self,
        profile: str,
        procfs: ProcFs,
        stacks: StackReader,
        tasks: TaskReader,
        probes: ProbeManager | None = None,
        debugger_capability: Callable[[Session], dict[str, Any]] | None = None,
    ):
        self._profile = profile
        self._procfs = procfs
        self._stacks = stacks
        self._tasks = tasks
        self._probes = probes or ProbeManager(procfs, Redactor())
        self._debugger_capability = debugger_capability
        self._sessions: dict[str, Session] = {}
        self._counter = 0

    def _refresh(self, session: Session) -> None:
        """A session is bound to a pid and that process's start time: check both."""
        if session.state != "Exited" and self._procfs.start_ticks(session.pid) != session.start_ticks:
            session.state = "Exited"

    async def _capabilities(self, session: Session) -> dict[str, dict[str, Any]]:
        try:
            session.python_version = await self._stacks.probe(session.pid)
            stacks: dict[str, Any] = {"available": True}
        except ToolFailure as failure:
            stacks = {"available": False, "reason": str(failure)}
        try:
            await self._tasks.probe(session.pid, session.start_ticks, session.python_version)
            tasks: dict[str, Any] = {"available": True}
        except ToolFailure as failure:
            tasks = {"available": False, "reason": str(failure)}
        if self._debugger_capability is not None:
            debugger = self._debugger_capability(session)
        else:
            debugger = {"available": False, "reason": "The server runs with the observe profile."}
        return {
            "stacks": stacks,
            "tasks": tasks,
            "probes": await self._probes.capability(session.pid, session.start_ticks, session.python_version),
            "debugger": debugger,
        }

    async def attach(self, pid: int) -> dict[str, Any]:
        return (await self.open(pid)).info(with_capabilities=True)

    async def open(self, pid: int) -> Session:
        """The session of a running process: the existing one, or a new one."""
        process = self._procfs.read(pid)
        if process is None:
            raise ToolFailure(
                f"There is no process {pid}. Use list_processes to see the ones this server can see."
            )
        # Refused only when known not to be Python. When the server may not look
        # (is_python is None) the session opens and its capabilities say why.
        if process.is_python is False:
            raise ToolFailure(
                f"Process {pid} ({process.name}) has no Python interpreter loaded. "
                "list_processes with pythonOnly=true lists the Python ones."
            )
        for session in self._sessions.values():
            if session.pid == pid and session.start_ticks == process.start_ticks:
                return session
        self._counter += 1
        session = Session(f"s{self._counter}", pid, process.start_ticks, process.user)
        session.started_at = self._procfs.started_at(process.start_ticks)
        session.capabilities = await self._capabilities(session)
        self._sessions[session.session_id] = session
        return session

    async def rebind(self, session: Session, pid: int) -> None:
        """A restarted process keeps its session: bind it to the new pid and start time."""
        process = self._procfs.read(pid)
        if process is None:
            raise ToolFailure(f"The restarted process {pid} exited before its session could be bound to it.")
        session.pid, session.start_ticks, session.user = pid, process.start_ticks, process.user
        session.started_at = self._procfs.started_at(process.start_ticks)
        session.state = "Running"
        # The old process's probes end as TargetExited; their captures stay readable.
        await self._probes.retarget(session.session_id, pid, process.start_ticks)
        session.capabilities = await self._capabilities(session)

    def all(self) -> list[Session]:
        return list(self._sessions.values())

    def get(self, session_id: str | None) -> Session:
        if session_id is not None:
            session = self._sessions.get(session_id)
            if session is None:
                raise ToolFailure(f"There is no session '{session_id}'. {self._choices()}")
        elif len(self._sessions) == 1:
            session = next(iter(self._sessions.values()))
        elif not self._sessions:
            raise ToolFailure("There is no session yet. Open one with attach(pid).")
        elif self._profile == "debug":
            # As in ClrVoyant: the session that stopped most recently.
            stopped = [s for s in self._sessions.values() if s.last_stopped]
            if not stopped:
                raise ToolFailure(
                    f"Several sessions are open and none has stopped yet: pass sessionId. {self._choices()}"
                )
            session = max(stopped, key=lambda s: s.last_stopped)
        else:
            # Observing sessions never stop, so none is "the active one": a default
            # would silently pick the wrong worker of a multi-process server.
            raise ToolFailure(f"Several sessions are open: pass sessionId. {self._choices()}")
        self._refresh(session)
        return session

    def running(self, session_id: str | None) -> Session:
        session = self.get(session_id)
        if session.state == "Exited":
            raise ToolFailure(
                f"The process of session '{session.session_id}' (pid {session.pid}) has exited. "
                "Close the session; attach again if the service was restarted."
            )
        return session

    def _choices(self) -> str:
        if not self._sessions:
            return "No session is open."
        listed = ", ".join(f"{s.session_id} (pid {s.pid})" for s in self._sessions.values())
        return f"Open sessions: {listed}."

    def list(self) -> list[dict[str, Any]]:
        for session in self._sessions.values():
            self._refresh(session)
        return [s.info(with_capabilities=False) for s in self._sessions.values()]

    async def status(self, session_id: str | None) -> dict[str, Any]:
        session = self.get(session_id)
        if session.state != "Exited":
            session.capabilities = await self._capabilities(session)
        return session.info(with_capabilities=True)

    def probes(self, session: Session) -> ProbeSession:
        """The probes of a session."""
        return self._probes.session(
            session.session_id, session.pid, session.start_ticks, session.python_version
        )

    async def armable(self, session_id: str | None) -> Session:
        """A session a probe can be set in now (docs/tool-contract.md, "Observe tools in a
        debug session")."""
        session = self.running(session_id)
        probes = session.capabilities.get("probes", {})
        if not probes.get("available"):
            # A refusal stored earlier (at attach, say) may have passed since: decide on what
            # is true now, as session_status would report it. A stored "available" is not
            # checked again: an install that cannot be made ends the probe as Failed.
            probes = await self._probes.capability(session.pid, session.start_ticks, session.python_version)
            session.capabilities["probes"] = probes
        if not probes.get("available"):
            raise ToolFailure(probes.get("reason") or "Line probes are not available on this target.")
        debugger = session.debugger
        if debugger is not None and (debugger.pending or debugger.state == "Starting"):
            # The target holds one script waiting to run: the probe loader would replace the
            # debugger's. Starting covers an attach still within its own timeoutMs.
            raise ToolFailure(
                f"The debugger is still attaching to session '{session.session_id}': set the probe "
                "once session_status shows it attached (mode Debug), or after it gave up."
            )
        self.check_not_stopped(session, "set")
        return session

    def check_not_stopped(self, session: Session, action: str) -> None:
        """Probes are neither set nor removed while the debugger holds the target stopped, so
        that the two engines never act on the target at once."""
        debugger = session.debugger
        if debugger is not None and not debugger.pending and debugger.state == "Stopped":
            raise ToolFailure(
                f"Session '{session.session_id}' is stopped in the debugger: a probe cannot be {action} "
                "while it is. Resume it first (continue), then try again."
            )

    def probe_script_waiting(self, session: Session) -> str | None:
        """Why a probe script may still be waiting to run in the target, or None."""
        return self._probes.in_flight(session.session_id)

    async def close(self, session_id: str | None, terminate: bool | None) -> str:
        if terminate is not None and self._profile == "observe":
            raise ToolFailure(
                "terminate is not available in the observe profile: this server never ends a process. "
                "Call close_session without it."
            )
        session = self.get(session_id)
        if session.debugger is not None:
            session.debugger.check_close(terminate)
        del self._sessions[session.session_id]
        return await self._end(session, terminate)

    async def _end(self, session: Session, terminate: bool | None) -> str:
        # The debugger first: detaching resumes a stopped target, so its probes can then be
        # removed by the target itself; ending a launched process ends its probes with it.
        debugger = session.debugger
        try:
            if debugger is not None:
                # A process the server launched is ended by default; one it attached to is not.
                await debugger.close(terminate=debugger.kind != "attach" if terminate is None else terminate)
            elif terminate and session.state != "Exited":
                from pyvoyant.debug.access import kill

                kill(session.pid, session.start_ticks)
        finally:
            # Whatever happened to the debugger, the probes are not left behind.
            closed = await self._probes.close(session.session_id)
        return closed

    async def close_all(self) -> None:
        """When the server stops: every session ends as close_session would end it. One that
        fails to end is logged, and the others are still ended."""
        while self._sessions:
            _, session = self._sessions.popitem()
            try:
                await self._end(session, None)
            except Exception:
                log.exception("ending session %s at shutdown", session.session_id)
