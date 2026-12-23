"""What the server learns about processes from /proc, without touching them."""

import datetime
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

COMMAND_LINE_LIMIT = 1000
PASSWD_LIMIT = 1024 * 1024
_USER_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}\$?")
# What the kernel appends to the path of a mapped file, or of an executable, that was removed or
# replaced on disk: an upgrade of Python does it to every process that is running it.
DELETED = " (deleted)"
_INTERPRETER = re.compile(r"(^|/)(python[\d.]*|libpython[\d.]+[a-z]*\.so[\d.]*)$")


def parse_start_ticks(stat_line: str) -> int | None:
    """Field 22 of /proc/<pid>/stat: when the process started, in clock ticks since boot."""
    # The command name sits in parentheses and may itself contain spaces and
    # parentheses: the numeric fields start after the last ')'.
    fields = stat_line[stat_line.rfind(")") + 2 :].split()
    try:
        return int(fields[19])
    except (IndexError, ValueError):
        return None


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    parent_pid: int
    name: str
    user: str
    start_ticks: int
    is_python: bool | None  # None: the mappings cannot be read, so it cannot be decided
    command_line: str | None


def descends(table: Any, pid: int, ancestor: int, ancestor_start: int) -> bool:
    """Whether ``pid`` is a process below ``ancestor``, the process created at
    ``ancestor_start``, in ``table`` (this module's ProcFs, or winapi.Processes).

    A parent starts before its child. On Windows a process keeps its parent's id after the
    parent ends, and that id can be reused: a "parent" that started later is not the
    parent, and stopping there also keeps the walk from going round a cycle."""
    later: int | None = None
    while True:  # parent ids lead to the namespace's first process, whose parent is 0
        found = table.read(pid)
        if found is None or found.parent_pid <= 1:
            return False
        if later is not None and found.start_ticks > later:
            return False
        if found.parent_pid == ancestor:
            return ancestor_start <= found.start_ticks
        later, pid = found.start_ticks, found.parent_pid


def iso(moment: datetime.datetime) -> str:
    """A wall-clock time as the tools show it: UTC, to the second."""
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class ProcFs:
    """Reads a proc filesystem. The root is a parameter so that tests can supply a tree."""

    def __init__(self, root: str | os.PathLike[str] = "/proc"):
        self._root = Path(root)

    def pids(self) -> list[int]:
        try:
            names = os.listdir(self._root)
        except OSError:
            return []
        return sorted(int(name) for name in names if name.isdigit())

    def start_ticks(self, pid: int) -> int | None:
        """When the process started, in clock ticks since boot; None if it is gone.

        Together with the pid this identifies a process: a reused pid has a later start.
        """
        try:
            line = (self._root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        return parse_start_ticks(line)

    @staticmethod
    def started_at(start_ticks: int) -> str | None:
        """The wall-clock time of a start given in clock ticks since boot (None off Linux)."""
        try:
            ticks_per_second = os.sysconf("SC_CLK_TCK")
            boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
        except (AttributeError, OSError, ValueError):
            return None  # no boot clock here: a tree read off Linux, in the tests
        return iso(datetime.datetime.fromtimestamp(boot + start_ticks / ticks_per_second, datetime.UTC))

    def read(self, pid: int) -> ProcessInfo | None:
        base = self._root / str(pid)
        start = self.start_ticks(pid)
        if start is None:
            return None
        try:
            status = (base / "status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        fields = dict(row.split(":", 1) for row in status.splitlines() if ":" in row)
        try:
            name = fields["Name"].strip()
            parent = int(fields["PPid"])
            user = int(fields["Uid"].split()[1])  # real, effective, saved, fs
        except (KeyError, IndexError, ValueError):
            return None
        return ProcessInfo(
            pid=pid,
            parent_pid=parent,
            name=name,
            user=self._user_name(base, user),
            start_ticks=start,
            is_python=self._is_python(base),
            command_line=self._command_line(base),
        )

    def _is_python(self, base: Path) -> bool | None:
        """Whether the process has an interpreter binary or library mapped.

        Decided from the mappings, not from the process name, so that servers which
        rename themselves or embed the interpreter still count. The kernel shows the
        mappings only to a reader allowed to inspect the process (its own user, or a
        holder of CAP_SYS_PTRACE): to anyone else the answer is unknown, not "no".
        """
        try:
            maps = (base / "maps").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        for row in maps.splitlines():
            columns = row.split(None, 5)
            if len(columns) == 6 and _INTERPRETER.search(columns[5].strip().removesuffix(DELETED)):
                return True
        return False

    def _user_name(self, base: Path, uid: int) -> str:
        """The name the target's own user database gives to ``uid``, or the number as text.

        The database is the target's (it may live in another container), so it is
        content the target controls: it is opened without following a final link or
        blocking on a pipe, read up to a limit, and a name is accepted only if it
        looks like one.
        """
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            descriptor = os.open(base / "root" / "etc" / "passwd", flags)
        except OSError:
            return str(uid)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return str(uid)
            text = os.read(descriptor, PASSWD_LIMIT).decode("utf-8", errors="replace")
        except OSError:
            return str(uid)
        finally:
            os.close(descriptor)
        for row in text.splitlines():
            columns = row.split(":")
            if len(columns) >= 3 and columns[2] == str(uid) and _USER_NAME.fullmatch(columns[0]):
                return columns[0]
        return str(uid)

    def _command_line(self, base: Path) -> str | None:
        try:
            raw = (base / "cmdline").read_bytes()
        except OSError:
            return None
        text = raw.replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
        if not text:
            return None
        if len(text) > COMMAND_LINE_LIMIT:
            return text[:COMMAND_LINE_LIMIT] + "..."
        return text
