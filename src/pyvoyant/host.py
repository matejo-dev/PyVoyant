"""What differs between the platforms the server runs on, decided in one place (ADR-0005).

On Linux the server may run beside its target in another container and as another user:
it reaches the target through /proc (pyvoyant.procfs) and runs code next to the target
(pyvoyant.peer): in its own interpreter when that is the target's CPython version and it
holds what that takes (ADR-0006), otherwise in the target's interpreter, as a peer of the
target. On Windows the server and its target are the same user on the same machine: it
reaches the target through the Win32 API (pyvoyant.winapi) and runs the target's
interpreter as itself, inside a Job Object.
"""

import os
import sys
from typing import Any

from pyvoyant.peer import SETUP_FAILED, effective_capabilities
from pyvoyant.run import Completed, run

WINDOWS = sys.platform == "win32"

if WINDOWS:
    READ_ACCESS = "Reading needs the server to run as the target's user, and elevated if the target is"
    HELPER_ACCESS = "a server running as the target's user, and elevated if the target is"
else:
    READ_ACCESS = (
        "Reading needs the server to run as the target's user, on a target that has not made "
        "itself undumpable (prctl PR_SET_DUMPABLE), or to hold CAP_SYS_PTRACE"
    )
    HELPER_ACCESS = (
        "a server running as root with CAP_SYS_CHROOT, plus CAP_SYS_PTRACE when the target runs "
        "as another user or the kernel's Yama module restricts tracing (there the server must also "
        "run the target's CPython version, to act with its own interpreter)"
    )

# What the server's own interpreter takes to act on a target (ADR-0006): entering the
# target's filesystem view (CAP_SYS_CHROOT), taking its user (CAP_SETUID, CAP_SETGID),
# giving up every other capability (CAP_SETPCAP), and reading it (CAP_SYS_PTRACE).
_OWN_INTERPRETER = (18, 7, 6, 8, 19)


def process_table() -> Any:
    """The processes this server can see: pids, start times (in the table's own unit, which
    only the table converts to a wall-clock time), and what each one is."""
    if WINDOWS:
        from pyvoyant.winapi import Processes

        return Processes()
    from pyvoyant.procfs import ProcFs

    return ProcFs()


def own_interpreter() -> str:
    """The interpreter running this server, to start another one like it.

    On Windows a venv's python.exe is a launcher that runs the interpreter as its child
    (tests/unit/test_winapi.py), so a process started with it would not be the server's
    child, and ending it would leave the interpreter running: the interpreter is named."""
    if WINDOWS:
        return getattr(sys, "_base_executable", sys.executable)
    return sys.executable


def acts_itself(python_version: str | None) -> bool:
    """Whether code meant for the target runs in this server's own interpreter (ADR-0006):
    on Linux, when the target runs this interpreter's CPython version (major and minor)
    and the server holds every capability that takes."""
    if WINDOWS or not python_version:
        return False
    try:
        major, minor = (int(part) for part in python_version.split(".")[:2])
    except ValueError:
        return False
    if (major, minor) != sys.version_info[:2]:
        return False
    effective = effective_capabilities()
    return all(effective >> capability & 1 for capability in _OWN_INTERPRETER)


async def run_beside(
    pid: int,
    start_ticks: int,
    code: str,
    arguments: list[str],
    *,
    python_version: str | None,
    timeout: float,
    limit: int,
) -> Completed:
    """Runs ``code`` next to the target as ``python -I -S -c`` would: in this server's own
    interpreter when it can act on the target (acts_itself), otherwise in the target's
    (run_peer). Its stderr never reaches the caller, only the launcher's setup report."""
    if acts_itself(python_version):
        argv = [
            sys.executable,
            "-I",
            "-m",
            "pyvoyant.peer",
            "--reader",
            str(pid),
            str(start_ticks),
            code,
            *arguments,
        ]
        return await run(argv, timeout=timeout, limit=limit)
    return await run_peer(
        pid, start_ticks, ["-I", "-S", "-c", code, *arguments], timeout=timeout, limit=limit
    )


def _setup_failed(message: str) -> Completed:
    # The same report the Linux helper gives (pyvoyant.peer), so callers read one shape.
    return Completed(SETUP_FAILED, "", f"pyvoyant.peer: {message}\n")


async def run_peer(
    pid: int, start_ticks: int, arguments: list[str], *, timeout: float, limit: int
) -> Completed:
    """Runs the target's own interpreter with ``arguments``, next to the target.

    Its stderr is the target's text and never reaches the caller: only the helper's own
    setup report does, with exit code SETUP_FAILED.
    """
    if not WINDOWS:
        argv = [sys.executable, "-I", "-m", "pyvoyant.peer", str(pid), str(start_ticks), *arguments]
        return await run(argv, timeout=timeout, limit=limit)
    from pyvoyant import winapi

    try:
        # The handle stays open while the helper runs: the pid cannot name another process.
        with winapi.opened(pid, start_ticks) as handle:
            program = winapi.image_path(handle)
            if program is None:
                return _setup_failed("the program of the process could not be read")
            if not winapi.is_interpreter_program(program):
                return _setup_failed(
                    "the process does not run a python executable "
                    "(an interpreter embedded in another program cannot be started on its own)"
                )
            # The same user as the target: the helper can do nothing the target's user could
            # not. The job keeps it to one process and ends it with the server.
            environment = {key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ}
            done = await run(
                [program, *arguments], timeout=timeout, limit=limit, env=environment, single_process=True
            )
    except winapi.Gone:
        return _setup_failed(f"process {pid} has exited")
    return Completed(done.code, done.out, "")
