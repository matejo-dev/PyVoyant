"""Whether the debugger may be attached to a running process, decided without touching it.

debugpy attaches by making the target run a script that exists only in the attaching
side's filesystem and then connect back to a loopback port. When the target cannot open
the file or reach the port, the attempt gives no answer at all and makes the target
print a traceback on its own stderr (debugpy 1.8.22, CPython 3.14). So
the server does not try when in doubt: it attaches only to a process that has its own
user, filesystem view and network namespace, and refuses whenever one of them cannot be
read. On Windows the server and its targets share the machine's filesystem and network,
so the rule is the user alone, plus being allowed to write to the target
(pyvoyant.winapi.attach_refusal).
"""

import os
import re
import signal
from pathlib import Path

from pyvoyant.host import WINDOWS
from pyvoyant.peer import CAP_SYS_PTRACE, effective_capabilities, yama_scope
from pyvoyant.procfs import DELETED, parse_start_ticks

_INTERPRETER = re.compile(r"python[\d.]*")


def _effective_uid(base: Path) -> int:
    for row in (base / "status").read_text(encoding="utf-8", errors="replace").splitlines():
        if row.startswith("Uid:"):
            return int(row.split()[2])
    raise ValueError("no Uid line")


def _same_root(base: Path, own: Path) -> bool:
    theirs, mine = os.stat(base / "root"), os.stat(own / "root")
    return (theirs.st_dev, theirs.st_ino) == (mine.st_dev, mine.st_ino)


def attach_refusal(pid: int, proc: str | os.PathLike[str] = "/proc") -> str | None:
    """Why the debugger must not be attached to ``pid``, or None when it may be."""
    if WINDOWS:
        from pyvoyant import winapi

        return winapi.attach_refusal(pid)
    base, own = Path(proc) / str(pid), Path(proc) / "self"
    try:
        uid = _effective_uid(base)
        if uid != os.geteuid():
            return (
                f"debug_attach is refused: process {pid} runs as user {uid} and this server as "
                f"user {os.geteuid()}. The debugger can only be attached to a process of the "
                "server's own user, in its filesystem view and network namespace: start the "
                "server that way, or use debug_launch."
            )
        for namespace, what in (("mnt", "mount namespace"), ("net", "network namespace")):
            if os.readlink(base / "ns" / namespace) != os.readlink(own / "ns" / namespace):
                return (
                    f"debug_attach is refused: process {pid} is in another {what} than this "
                    "server (another container?). The debugger can only be attached to a process "
                    "that shares the server's filesystem view and network namespace; run the "
                    "server inside the target's container, or use debug_launch."
                )
        if not _same_root(base, own):
            return (
                f"debug_attach is refused: process {pid} has another root directory than this "
                "server. The debugger can only be attached to a process that shares the "
                "server's filesystem view."
            )
        # The process that injects the debugger is never an ancestor of the target, so
        # under Yama only CAP_SYS_PTRACE lets it in (tests/integration/test_debug.py).
        scope = yama_scope()
        if scope >= 3:
            return (
                "debug_attach is refused: the kernel's Yama module (kernel.yama.ptrace_scope = 3) "
                "lets no process attach to another. Use debug_launch."
            )
        if scope and not effective_capabilities() >> CAP_SYS_PTRACE & 1:
            return (
                f"debug_attach is refused: the kernel's Yama module (kernel.yama.ptrace_scope = "
                f"{scope}) lets only a holder of CAP_SYS_PTRACE attach to process {pid}, and this "
                "server holds none. Start the server with CAP_SYS_PTRACE, or use debug_launch."
            )
    except (OSError, ValueError, IndexError) as error:
        reason = getattr(error, "strerror", None) or "unreadable"
        return (
            f"debug_attach is refused: whether process {pid} shares this server's user, "
            f"filesystem view and network namespace cannot be checked ({reason}), and the "
            "server does not try when in doubt."
        )
    return None


def target_interpreter(pid: int, proc: str | os.PathLike[str] = "/proc") -> str:
    """The interpreter the target runs, to drive the attach (it must match the target's version).

    Read from the target's executable link: the attach rule has already established that
    the target's filesystem view is the server's, so the path means the same file here.
    """
    if WINDOWS:
        from pyvoyant import winapi

        return winapi.interpreter_of(pid)
    try:
        path = os.readlink(Path(proc) / str(pid) / "exe")
    except OSError as error:
        raise ValueError(f"its executable cannot be read ({error.strerror})") from error
    if path.endswith(DELETED):
        raise ValueError(
            "its python executable is no longer on disk (replaced by an upgrade?), and it has to "
            "drive the attach. Restart the process to debug it"
        )
    if not _INTERPRETER.fullmatch(os.path.basename(path)):
        raise ValueError(
            "it does not run a python executable (an interpreter embedded in another "
            "program cannot drive the attach)"
        )
    return path


def kill(pid: int, start_ticks: int, proc: str | os.PathLike[str] = "/proc") -> bool:
    """Kills ``pid`` through a handle that cannot be reused, if it is still the same process.

    Returns False when the process is gone or has been replaced by another one.
    """
    if WINDOWS:
        from pyvoyant import winapi

        return winapi.kill(pid, start_ticks)
    try:
        handle = os.pidfd_open(pid)
    except ProcessLookupError:
        return False
    try:
        # The handle now pins this process: check that it is the one the session is bound to.
        try:
            stat = (Path(proc) / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        if parse_start_ticks(stat) != start_ticks:
            return False
        signal.pidfd_send_signal(handle, signal.SIGKILL)
        return True
    finally:
        os.close(handle)
