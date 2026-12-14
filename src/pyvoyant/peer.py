"""Starts the target's own interpreter as a peer of the target.

Run as ``python -I -m pyvoyant.peer <pid> <start ticks> <interpreter arguments...>``,
in a process of its own. It turns itself into a peer of the target (the target's
filesystem view, user and groups, no capability the target lacks, no way to gain
privilege on exec) and then replaces itself with the target's interpreter. That
interpreter and everything on the target's filesystem belong to the target's user and
are untrusted, so (docs/tool-contract.md, under list_tasks):

- it holds the target's capabilities and no others: none for a non-root target, the
  target's permitted set for a root one (the kernel lets a process read the memory of
  another of the same user only if it holds at least that process's capabilities);
- a target in another user namespace is refused: its capabilities and ids mean
  something else there, and would be granted here in the server's namespace;

- the process is named once, by a descriptor of its /proc directory: if the target
  exits and its pid is reused, every later step fails instead of following the pid;
- exec can never grant privilege (no_new_privs is the first step);
- it can start no process or thread, so nothing it starts outlives it (except for a
  root target, which the kernel exempts from that limit);
- once inside the target's filesystem view nothing is imported, and no signal runs
  Python code: an import there would load the target's files with the server's
  privileges (CPython 3.13+ imports ``traceback`` to print an exception);
- the interpreter's stderr is discarded: it is the target's text, and the server
  never puts the target's text in an error message.

On failure it writes one line to stderr and exits with SETUP_FAILED, without running
any Python shutdown code.
"""

import ctypes
import os
import re
import signal
import sys
from dataclasses import dataclass

from pyvoyant.procfs import parse_start_ticks

if sys.platform != "win32":
    # Here, not where it is used: nothing may be imported inside the target's view (above).
    # Windows has no such module, and uses nothing here that needs it.
    import resource

SETUP_FAILED = 125
PR_CAPBSET_DROP = 24
PR_SET_NO_NEW_PRIVS = 38
PR_CAP_AMBIENT = 47
PR_CAP_AMBIENT_CLEAR_ALL = 4
LINUX_CAPABILITY_VERSION_3 = 0x20080522
_INTERPRETER = re.compile(r"python[\d.]*t?")


class SetupFailed(Exception):
    pass


@dataclass(frozen=True)
class Credentials:
    uid: int
    gid: int
    groups: tuple[int, ...]
    permitted: int
    bounding: int


def _read(process: int, name: str) -> str:
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=process)
    try:
        return os.read(descriptor, 65536).decode("utf-8", errors="replace")
    finally:
        os.close(descriptor)


def open_process(pid: int, start_ticks: int, proc: str = "/proc") -> int:
    """A descriptor of the process's /proc directory, checked to be the session's process."""
    try:
        process = os.open(f"{proc}/{pid}", os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise SetupFailed(f"process {pid} has exited") from error
    try:
        if parse_start_ticks(_read(process, "stat")) != start_ticks:
            raise SetupFailed(f"process {pid} has exited")
    except (OSError, SetupFailed) as error:
        os.close(process)
        raise SetupFailed(f"process {pid} has exited") from error
    return process


def credentials(process: int) -> Credentials:
    """The target's effective identity and capability sets, from its status file."""
    fields: dict[str, list[str]] = {}
    try:
        text = _read(process, "status")
    except OSError as error:
        raise SetupFailed(f"the credentials of the process could not be read: {error.strerror}") from error
    for row in text.splitlines():
        key, _, value = row.partition(":")
        fields[key] = value.split()
    try:
        return Credentials(
            uid=int(fields["Uid"][1]),  # real, effective, saved, fs
            gid=int(fields["Gid"][1]),
            groups=tuple(int(group) for group in fields.get("Groups", [])),
            permitted=int(fields["CapPrm"][0], 16),
            bounding=int(fields["CapBnd"][0], 16),
        )
    except (KeyError, IndexError, ValueError) as error:
        raise SetupFailed("the credentials of the process could not be read") from error


def interpreter(process: int) -> str:
    """The path, inside the target's filesystem, of the program the target runs."""
    try:
        program = os.readlink("exe", dir_fd=process)
    except OSError as error:
        raise SetupFailed(f"the program of the process could not be read: {error.strerror}") from error
    if not program.startswith("/") or program.endswith(" (deleted)"):
        raise SetupFailed("the program of the process is no longer on disk")
    # The program's name is the target's choice: it stays out of the message.
    if not _INTERPRETER.fullmatch(os.path.basename(program)):
        raise SetupFailed(
            "the process does not run a python executable "
            "(an interpreter embedded in another program cannot be started on its own)"
        )
    return program


def _capset(libc: ctypes.CDLL, permitted: int) -> int:
    header = (ctypes.c_uint32 * 2)(LINUX_CAPABILITY_VERSION_3, 0)
    low, high = permitted & 0xFFFFFFFF, permitted >> 32
    data = (ctypes.c_uint32 * 6)(low, low, 0, high, high, 0)  # effective, permitted, inheritable
    return libc.capset(header, data)


def same_user_namespace(process: int) -> bool:
    try:
        theirs = os.stat("ns/user", dir_fd=process)
        ours = os.stat("/proc/self/ns/user")
    except OSError as error:
        raise SetupFailed(f"the user namespace of the process could not be read: {error.strerror}") from error
    return (theirs.st_dev, theirs.st_ino) == (ours.st_dev, ours.st_ino)


def _last_capability(path: str = "/proc/sys/kernel/cap_last_cap") -> int:
    """The highest capability number this kernel knows: every one up to it is dropped."""
    try:
        with open(path, encoding="ascii") as file:
            return int(file.read())
    except (OSError, ValueError) as error:
        raise SetupFailed(
            f"the kernel's highest capability number could not be read from {path}: {error}"
        ) from None


def become_peer(pid: int, start_ticks: int) -> str:
    """Turns the calling process into a peer of the target. Irreversible.

    Returns the path of the target's interpreter, to be executed next. Everything that
    can need an import or a file of the server happens before the filesystem switch.
    """
    libc = ctypes.CDLL(None, use_errno=True)

    def check(result: int, step: str) -> None:
        if result != 0:
            raise SetupFailed(f"{step} failed: {os.strerror(ctypes.get_errno())}")

    check(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "forbidding new privileges")
    last_cap = _last_capability()
    process = open_process(pid, start_ticks)
    if not same_user_namespace(process):
        raise SetupFailed("the process runs in another user namespace, which is not supported")
    program = interpreter(process)
    who = credentials(process)
    # From here on an import must fail rather than load the target's files, including
    # a submodule of a package already loaded (which would search the package's path).
    # Only modules built into the server's own interpreter binary remain importable.
    built_in = ("BuiltinImporter", "FrozenImporter")
    sys.meta_path[:] = [finder for finder in sys.meta_path if getattr(finder, "__name__", "") in built_in]
    sys.path_hooks[:] = []
    sys.path[:] = []
    sys.path_importer_cache.clear()
    try:
        os.fchdir(process)
        os.chroot("root")  # the root of the process this descriptor names, not of the pid
    except OSError as error:
        raise SetupFailed(f"entering the filesystem of process {pid} failed: {error.strerror}") from error
    os.chdir("/")
    os.close(process)
    # Bounding set first: for a root target it limits what exec could grant.
    for cap in range(last_cap + 1):
        if not who.bounding >> cap & 1:
            check(libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0), f"dropping capability {cap}")
    check(libc.prctl(PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0), "clearing ambient capabilities")
    try:
        os.setgroups(list(who.groups))
        os.setgid(who.gid)
        os.setuid(who.uid)
    except OSError as error:
        raise SetupFailed(f"switching to the target's user failed: {error.strerror}") from error
    # Root target: only what it is permitted. Any other: nothing (setuid already
    # cleared the permitted set; this also clears the inheritable one).
    check(_capset(libc, who.permitted if who.uid == 0 else 0), "limiting capabilities to the target's")
    # No process or thread of its own: a child that detached into a new session would
    # outlive the helper's end, in the server's cgroup and namespaces (measured). The
    # target's user already runs the target, so a limit of one refuses every fork.
    # Set after the user switch: set before, it would make the exec itself fail. The
    # kernel does not apply it to root, nor to a holder of CAP_SYS_RESOURCE or
    # CAP_SYS_ADMIN, so a root target's helper can still start children. Lowering both
    # limits cannot fail.
    resource.setrlimit(resource.RLIMIT_NPROC, (1, 1))
    return program


def _fail(message: str) -> None:
    os.write(2, f"pyvoyant.peer: {message}\n".encode("utf-8", "replace"))
    os._exit(SETUP_FAILED)  # no shutdown code: it could import


def main(argv: list[str] | None = None) -> None:
    # A signal now ends or stops the process in the kernel; it never runs Python code.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    args = sys.argv[1:] if argv is None else argv
    report = None
    try:
        if len(args) < 2 or not args[0].isdigit() or not args[1].isdigit():
            raise SetupFailed("usage: python -I -m pyvoyant.peer <pid> <start ticks> <arguments...>")
        report = os.dup(2)  # close-on-exec: gone once the interpreter runs
        discard = os.open("/dev/null", os.O_WRONLY)
        program = become_peer(int(args[0]), int(args[1]))
        os.dup2(discard, 2)
        os.execve(program, [program, *args[2:]], {})  # an empty environment
    except SetupFailed as failure:
        _fail(str(failure))
    except OSError as error:
        if report is not None:
            os.dup2(report, 2)
        _fail(f"starting the target's interpreter failed: {error.strerror}")
    except BaseException as error:  # never let the default handler print (and import)
        _fail(f"unexpected {type(error).__name__}")


if __name__ == "__main__":
    main()
