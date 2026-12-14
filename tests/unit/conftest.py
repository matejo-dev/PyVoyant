"""Shared fixtures: a proc tree on disk and a stack reader that replays recorded output."""

import json
import os
import select
import subprocess
import sys
from pathlib import Path

import pytest

from pyvoyant.procfs import ProcFs
from pyvoyant.stacks import StackReader
from pyvoyant.tasks import TaskReader

# Modules built on Linux mechanisms throughout (a /proc tree, the chroot peer helper,
# signals and user ids at import time). Their Windows counterparts are exercised by
# test_windows_live.py and test_winapi.py.
collect_ignore = (
    [
        "test_both_engines.py",
        "test_debug_adapter_faults.py",
        "test_debug_profile.py",
        "test_exchange.py",
        "test_peer.py",
    ]
    if sys.platform == "win32"
    else []
)


def yama_restricts() -> bool:
    """Whether the kernel's Yama module lets only a holder of CAP_SYS_PTRACE (or an ancestor)
    read another process of the same user: ptrace_scope 1 or more, Ubuntu's default."""
    try:
        with open("/proc/sys/kernel/yama/ptrace_scope", encoding="ascii") as scope:
            return int(scope.read()) >= 1
    except (OSError, ValueError):
        return False


def read_line(process: subprocess.Popen, seconds: float = 30.0) -> bytes:
    """The next line the process prints on its stdout pipe, waited for at most `seconds`
    (Linux: select does not take pipes on Windows)."""
    readable, _, _ = select.select([process.stdout], [], [], seconds)
    assert readable, f"process {process.pid} printed nothing within {seconds} s"
    return process.stdout.readline()


def private(folder: Path) -> Path:
    """``folder``, made reachable by its user, SYSTEM and the Administrators only on Windows,
    where probes are offered in no folder other accounts can reach (exchange.unusable). On
    Linux the probes' place is not a folder; it is returned as it is."""
    if sys.platform == "win32":
        shown = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, check=True
        )
        sid = shown.stdout.strip().split(",")[-1].strip('"')
        full = [f"*{account}:(OI)(CI)F" for account in (sid, "S-1-5-18", "S-1-5-32-544")]
        subprocess.run(["icacls", str(folder), "/reset"], capture_output=True, check=True)
        subprocess.run(
            ["icacls", str(folder), "/inheritance:r", "/grant:r", *full], capture_output=True, check=True
        )
    return folder


PYTHON_MAPS = "7f00-7f01 r-xp 00000000 08:01 1234 /usr/local/bin/python3.12\n"
OTHER_MAPS = "7f00-7f01 r-xp 00000000 08:01 1234 /usr/bin/sleep\n"

# Shape of `py-spy dump --json --locals` 0.4.4, recorded from deadlocked targets
# on CPython 3.9, 3.12 and 3.14.
RECORDED = [
    {
        "pid": 7,
        "thread_id": 140000000000001,
        "thread_name": "MainThread",
        "os_thread_id": 7,
        "active": False,
        "owns_gil": False,
        "frames": [
            {
                "name": "take_twice",
                "filename": "/srv/hang.py",
                "module": None,
                "short_filename": "hang.py",
                "line": 34,
                "locals": [
                    {"name": "lock", "addr": 1, "arg": True, "repr": "<_thread.lock at 0x7f01>"},
                    {"name": "order_id", "addr": 2, "arg": True, "repr": "42"},
                    {"name": "customer", "addr": 3, "arg": False, "repr": '"acme"'},
                    {"name": "api_token", "addr": 4, "arg": False, "repr": '"s3cr3t"'},
                    {"name": "headers", "addr": 5, "arg": False, "repr": '{"Authorization": "Bearer x"}'},
                ],
            },
            {"name": "deadlock", "filename": "/srv/hang.py", "line": 41, "locals": []},
            {"name": "<module>", "filename": "/srv/hang.py", "line": 80, "locals": []},
        ],
    },
    {
        "pid": 7,
        "thread_id": 140000000000002,
        "thread_name": "worker-spin",
        "os_thread_id": 9,
        "active": True,
        "owns_gil": True,
        "frames": [{"name": "spin", "filename": "/srv/hang.py", "line": 25, "locals": []}],
    },
    {
        # CPython 3.9: the reader has no OS thread id.
        "pid": 7,
        "thread_id": 140000000000003,
        "thread_name": None,
        "os_thread_id": None,
        "active": False,
        "owns_gil": False,
        "frames": [],
    },
]

# Shape printed by tasks.SCRIPT, recorded from CPython 3.14.10: a task awaited by
# another, innermost frame first, waiters given by task id.
TASK_ROWS = [
    [11, 1000, "Task-1", [["main", "/srv/app.py", 6]], []],
    [11, 2000, "gatherer", [["gatherer", "/srv/app.py", 3]], [1000]],
    [11, 3000, "Task-2", [["sleep", "/usr/lib/asyncio/tasks.py", 716], ["leaf", "/srv/app.py", 2]], [2000]],
]

TEXT_DUMP = "Process 7: python hang.py\nPython v3.12.8 (/usr/local/bin/python3.12)\n\nThread 7 (idle)\n"


def add_process(
    root: Path,
    pid: int,
    *,
    name: str = "python",
    parent: int = 1,
    uid: int = 1000,
    start: int = 5000,
    maps: str = PYTHON_MAPS,
    cmdline: bytes = b"python\0hang.py\0",
    passwd: str | None = "root:x:0:0::/root:/bin/sh\napp:x:1000:1000::/home/app:/bin/sh\n",
) -> Path:
    base = root / str(pid)
    base.mkdir(parents=True)
    tail = " ".join(["S", str(parent)] + ["0"] * 17 + [str(start)] + ["0"] * 5)
    (base / "stat").write_text(f"{pid} ({name}) {tail}\n", encoding="utf-8")
    (base / "status").write_text(
        f"Name:\t{name}\nPPid:\t{parent}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n", encoding="utf-8"
    )
    (base / "maps").write_text(maps, encoding="utf-8")
    (base / "cmdline").write_bytes(cmdline)
    if passwd is not None:
        (base / "root" / "etc").mkdir(parents=True)
        (base / "root" / "etc" / "passwd").write_text(passwd, encoding="utf-8")
    return base


class FakePySpy:
    """Stands in for the py-spy process: records the calls, replays an answer."""

    def __init__(self, threads=RECORDED, text=TEXT_DUMP):
        self.calls: list[list[str]] = []
        self.threads = threads
        self.text = text
        self.failure: str | None = None
        self.script: list = []  # answers or exceptions consumed before the default

    async def __call__(self, arguments: list[str]) -> tuple[int, str, str]:
        self.calls.append(arguments)
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            return step
        if self.failure is not None:
            return 1, "", self.failure
        if "--json" in arguments:
            return 0, json.dumps(self.threads), ""
        return 0, self.text, ""


class FakeTaskHelper:
    """Stands in for the reader run next to the target (tasks.run_reader)."""

    def __init__(self, rows=TASK_ROWS):
        self.calls: list[tuple[int, int, str]] = []
        self.versions: list[str | None] = []  # the target's version each call was given
        self.rows = rows
        self.script: list = []

    async def __call__(
        self, pid: int, start_ticks: int, mode: str, python_version: str | None = None
    ) -> tuple[int, str, str]:
        self.calls.append((pid, start_ticks, mode))
        self.versions.append(python_version)
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, BaseException):
                raise step
            return step
        return 0, json.dumps(len(self.rows) if mode == "count" else self.rows), ""


@pytest.fixture
def proc_root(tmp_path: Path) -> Path:
    root = tmp_path / "proc"
    root.mkdir()
    (root / "self").mkdir()  # non-numeric entries exist in a real /proc
    add_process(root, 7)
    add_process(root, 8, name="sleep", uid=0, maps=OTHER_MAPS, cmdline=b"sleep\0infinity\0")
    return root


@pytest.fixture
def procfs(proc_root: Path) -> ProcFs:
    return ProcFs(proc_root)


@pytest.fixture
def py_spy() -> FakePySpy:
    return FakePySpy()


@pytest.fixture
def stacks(py_spy: FakePySpy) -> StackReader:
    return StackReader(py_spy)


@pytest.fixture
def task_helper() -> FakeTaskHelper:
    return FakeTaskHelper()


@pytest.fixture
def tasks(task_helper: FakeTaskHelper) -> TaskReader:
    return TaskReader(task_helper)


@pytest.fixture
def without_coverage(monkeypatch):
    """Processes started under the debugger do not run coverage.

    Coverage follows subprocesses through environment variables (pyproject.toml); a
    debuggee that also ran it would have two tracers. Nothing of pyvoyant runs there.
    """
    for key in list(os.environ):
        if key.startswith("COVERAGE"):
            monkeypatch.delenv(key)
