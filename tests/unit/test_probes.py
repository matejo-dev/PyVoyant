"""The probe tools as an MCP client sees them, with the agent running in this process.

The injection is the only part replaced: instead of sys.remote_exec scheduling the
loader on a target's main thread, the loader is executed here, in a namespace of its
own, exactly as the target's interpreter executes it. The directory, the files, the
agent and sys.monitoring are the real ones. Tests that need no agent write the files a
target could write, including hostile ones. test_probes_live.py injects for real.
"""

import asyncio
import builtins
import itertools
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import Client

from pyvoyant import agent
from pyvoyant import probes as probes_module
from pyvoyant.errors import ToolFailure
from pyvoyant.exchange import FolderPlace, Place, unusable
from pyvoyant.peer import SETUP_FAILED
from pyvoyant.probes import (
    AGENT_VERSION,
    DROP_RANGES,
    INJECT,
    MAX_HELD,
    REMOTE_DEBUG_DISABLED,
    REMOTE_DEBUG_NOT_BUILT,
    Probe,
    ProbeManager,
    ProbeSession,
)
from pyvoyant.server import build_server
from pyvoyant.sessions import Session, SessionManager
from pyvoyant.stacks import StackReader
from pyvoyant.tasks import TaskReader
from pyvoyant.values import Redactor

from . import probed
from .conftest import TEXT_DUMP, FakePySpy, FakeTaskHelper, private
from .probed import Caller, line_of

needs_monitoring = pytest.mark.skipif(sys.version_info < (3, 12), reason="sys.monitoring needs CPython 3.12+")
PROBE_TOOLS = {"set_probe", "list_probes", "get_captures", "remove_probe"}


class Target:
    """Stands in for sys.remote_exec: runs the injected loader as the target would."""

    def __init__(self):
        self.scripts: list[str] = []
        self.answer: tuple[int, str] | BaseException = (0, "")
        self.deferred = False  # a main thread that does not run Python yet
        self.waiting: list[str] = []
        self.instead = None  # writes what a target would, in place of the agent
        self.check: tuple[int, str] = (0, "")  # the helper's answer when only asked if it could

    async def __call__(
        self, pid: int, start_ticks: int, script: str, python_version: str | None = None
    ) -> tuple[int, str]:
        if not script:
            return self.check
        self.scripts.append(script)
        if isinstance(self.answer, BaseException):
            raise self.answer
        if self.answer[0] != 0:
            return self.answer
        if self.instead is not None:
            self.instead(Path(script).parent)
        elif self.deferred:
            self.waiting.append(script)
        else:
            self.run(script)
        return 0, ""

    @staticmethod
    def run(script: str) -> None:
        # Read and closed before it runs, as sys.remote_exec does: on Windows 3.14.11 a
        # script could delete its own file while running (measured), which an open file
        # forbids there.
        with open(script, encoding="utf-8") as source:
            code = compile(source.read(), script, "exec")
        exec(code, {"__builtins__": builtins})  # a namespace of its own, as sys.remote_exec gives

    def release(self) -> None:
        while self.waiting:
            self.run(self.waiting.pop(0))


@pytest.fixture
def target(monkeypatch) -> Target:
    # The agent the loader finds already loaded is this package's module, so that the
    # coverage of its code is measured; one test removes it to load from the file.
    monkeypatch.setitem(sys.modules, agent.MODULE_NAME, agent)
    monkeypatch.setattr(agent, "VERSION", AGENT_VERSION)  # as the loader that loaded it would
    agent._attempts.clear()
    return Target()


@pytest.fixture
def target_tmp(tmp_path) -> Path:
    folder = tmp_path / "tmp"
    folder.mkdir()
    return private(folder)


# The directory each platform uses: on Windows the probes below run against FolderExchange.
WINDOWS = sys.platform == "win32"
posix_only = pytest.mark.skipif(WINDOWS, reason="builds the Linux directory (descriptors, uids)")


def locator(folder: Path):
    def locate(pid: int, start_ticks: int) -> Place | FolderPlace:
        if WINDOWS:
            return FolderPlace(str(folder))
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        return Place(descriptor, os.getuid(), os.getgid(), (), str(folder))

    return locate


@asynccontextmanager
async def connect(procfs, target, folder, version="3.14.0", tasks=None, locate=None, redactor=None):
    stacks = StackReader(FakePySpy(text=TEXT_DUMP.replace("3.12.8", version)))
    manager = ProbeManager(
        procfs, redactor or Redactor(("customer",)), injector=target, locator=locate or locator(folder)
    )
    server = build_server(
        "observe", procfs=procfs, stacks=stacks, tasks=tasks or TaskReader(FakeTaskHelper()), probes=manager
    )
    async with Client(server) as client:
        yield client


@pytest.fixture
async def client(procfs, target, target_tmp):
    async with connect(procfs, target, target_tmp) as connected:
        await call(connected, "attach", pid=7)
        yield connected
        if await call(connected, "list_sessions"):
            await call(connected, "close_session")
    for probe in list(agent._probes.values()):
        probe.end("Removed")
    deadline = time.monotonic() + 10
    while agent._thread is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not agent._probes


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    text = result.content[0].text
    return text if text == "closed" or text.startswith("closed;") else json.loads(text)


async def listed(client) -> list[dict]:
    """Every probe of the session: list_probes returns a page."""
    page = await call(client, "list_probes")
    assert page["truncated"] is False
    return page["items"]


async def error(client, tool, **arguments) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


def session_dir(folder: Path) -> Path:
    (found,) = folder.iterdir()
    return found


PROBED = {"file": "unit/probed.py", "content": "total = order_id * 2  # PROBED_LINE"}


# --- with the agent -------------------------------------------------------------------


@needs_monitoring
async def test_a_probe_is_armed_and_its_captures_arrive_oldest_first(client, target_tmp):
    probe = await call(client, "set_probe", **PROBED, intervalMs=100, maxCaptures=50)
    assert probe["state"] == "Armed"
    assert (probe["probeId"], probe["file"], probe["line"]) == ("p1", probed.__file__, line_of("PROBED_LINE"))
    assert probe["functions"] == ["handle"] and probe["installMs"] >= 0
    assert probe["expiresAt"].endswith("Z") and probe["maxCaptures"] == 50
    folder = session_dir(target_tmp)
    if not WINDOWS:  # there it inherits the user's temporary folder's access list instead
        assert folder.stat().st_mode & 0o777 == 0o700
    with Caller(probed.handle, 5, "acme"):
        first = await call(client, "get_captures", timeoutMs=5000)
        assert first["items"], first
        capture = first["items"][0]
        assert capture["seq"] == 1 and capture["probeId"] == "p1"
        assert capture["function"] == "handle" and capture["line"] == line_of("PROBED_LINE")
        assert capture["time"].endswith("Z") and capture["threadName"] == "probed-caller"
        values = {v["name"]: v["value"] for v in capture["locals"]}
        assert values["order_id"] == "5" and values["customer"] == "<redacted>"  # an extra name
        assert values["api_token"] == "<redacted>"
        assert capture["stack"][0]["function"] == "handle"
        later = await call(client, "get_captures", afterSeq=first["nextSeq"], timeoutMs=5000)
        assert later["items"] and later["items"][0]["seq"] > first["nextSeq"]
        assert not later["ended"] and later["dropped"] == 0
    (shown,) = await listed(client)
    assert shown["state"] == "Armed" and shown["captured"] >= 2


@needs_monitoring
async def test_a_probe_ends_at_max_captures_and_ended_says_to_stop(client):
    await call(client, "set_probe", **PROBED, intervalMs=100, maxCaptures=2)
    with Caller(probed.handle, 5, "acme"):
        deadline = time.monotonic() + 10
        while (page := await call(client, "get_captures", timeoutMs=1000))["ended"] is False:
            assert time.monotonic() < deadline
    assert len(page["items"]) == 2 and page["dropped"] == 0
    (probe,) = await listed(client)
    assert (probe["state"], probe["endReason"], probe["captured"]) == ("Ended", "MaxCaptures", 2)
    assert (await call(client, "get_captures", probeId="p1", afterSeq=page["nextSeq"]))["ended"]


@needs_monitoring
async def test_a_removed_probe_keeps_its_captures(client):
    await call(client, "set_probe", **PROBED, intervalMs=100)
    with Caller(probed.handle, 5, "acme"):
        assert (await call(client, "get_captures", timeoutMs=5000))["items"]
        removed = await call(client, "remove_probe", probeId="p1")
    assert (removed["state"], removed["endReason"]) == ("Ended", "Removed")
    assert await call(client, "remove_probe", probeId="p1") == removed  # idempotent
    kept = await call(client, "get_captures", timeoutMs=2000)
    assert kept["items"]
    assert "There is no probe 'p9'" in await error(client, "remove_probe", probeId="p9")
    assert "There is no probe 'p9'" in await error(client, "get_captures", probeId="p9")


@needs_monitoring
async def test_a_wrong_line_ends_the_probe_with_the_candidates(client):
    failed = await call(client, "set_probe", file="unit/probed.py", line=line_of("DEF_LINE"))
    assert (failed["state"], failed["endReason"]) == ("Ended", "Failed")
    assert "starts a function" in failed["error"]
    missing = await call(client, "set_probe", file="nowhere/probed.py", line=3)
    assert "loaded files with that name: " + probed.__file__ in missing["error"]
    assert (await call(client, "get_captures"))["ended"]


@needs_monitoring
async def test_a_pending_probe_is_withdrawn_before_it_runs(client, target, target_tmp):
    target.deferred = True
    pending = await call(client, "set_probe", **PROBED, timeoutMs=200)
    assert pending["state"] == "Pending" and "line" not in pending
    assert len(target.scripts) == 1
    removed = await call(client, "remove_probe", probeId="p1")
    assert (removed["state"], removed["endReason"]) == ("Ended", "Removed")
    second = await call(client, "set_probe", **PROBED, timeoutMs=200)
    assert second["state"] == "Pending"
    assert len(target.scripts) == 1  # never a second injection while one is pending
    target.release()  # the main thread runs Python again: the loader installs p2 only
    deadline = time.monotonic() + 5
    while (await listed(client))[1]["state"] == "Pending":
        assert time.monotonic() < deadline
    states = {p["probeId"]: p["state"] for p in await listed(client)}
    assert states == {"p1": "Ended", "p2": "Armed"}
    assert not (session_dir(target_tmp) / "probe-p1.json").exists()


async def test_a_probe_still_pending_at_its_expiry_is_never_installed(client, target):
    target.deferred = True
    await call(client, "set_probe", **PROBED, ttlMs=300, timeoutMs=0)
    deadline = time.monotonic() + 5
    while (probe := (await listed(client))[0])["state"] == "Pending":
        assert time.monotonic() < deadline
    assert probe["endReason"] == "Expired"
    target.release()
    assert not agent._probes


@needs_monitoring
async def test_closing_removes_the_probes_and_the_directory(client, target_tmp):
    await call(client, "set_probe", **PROBED)
    assert agent._probes
    assert await call(client, "close_session") == "closed"
    assert not list(target_tmp.iterdir())
    deadline = time.monotonic() + 5
    while agent._probes:
        assert time.monotonic() < deadline
        time.sleep(0.02)


async def test_with_an_injection_pending_the_loader_stays_until_it_has_run(client, target, target_tmp):
    target.deferred = True
    await call(client, "set_probe", **PROBED, timeoutMs=0)
    deadline = time.monotonic() + 5
    while not target.waiting:  # scheduled: the loader will run when the main thread does
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)
    assert await call(client, "close_session") == "closed"
    folder = session_dir(target_tmp)
    assert {"loader.py", "agent.py", "closed"} <= {path.name for path in folder.iterdir()}
    target.release()
    assert not folder.exists() and not agent._probes


@needs_monitoring
async def test_the_loader_loads_the_agent_from_the_directory(client, monkeypatch):
    monkeypatch.delitem(sys.modules, agent.MODULE_NAME)
    armed = await call(client, "set_probe", **PROBED)
    assert armed["state"] == "Armed"
    loaded = sys.modules[agent.MODULE_NAME]
    assert loaded is not agent and loaded.VERSION == AGENT_VERSION
    removed = await call(client, "remove_probe", probeId="p1")
    assert removed["endReason"] == "Removed"
    deadline = time.monotonic() + 5
    while loaded._thread is not None:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert loaded._tool is None


async def test_the_targets_exit_ends_its_probes(client, target, proc_root):
    target.instead = lambda folder: (take(folder), status_file(folder, "p1"))
    assert (await call(client, "set_probe", file="app.py", line=3))["state"] == "Armed"
    stat = proc_root / "7" / "stat"
    stat.write_text(stat.read_text(encoding="utf-8").replace(" 5000 ", " 5001 "), encoding="utf-8")
    async with asyncio.timeout(30):  # noticed at the next check; slow under coverage on 3.11
        while (probe := (await listed(client))[0])["state"] != "Ended":
            await asyncio.sleep(0.05)
    assert probe["endReason"] == "TargetExited"
    assert (await call(client, "get_captures"))["ended"]
    assert "has exited" in await error(client, "set_probe", **PROBED)
    assert await call(client, "close_session") == "closed"


@needs_monitoring
async def test_a_directory_deleted_under_an_armed_probe_ends_it_and_the_next_probe_gets_a_new_one(
    client, target_tmp
):
    assert (await call(client, "set_probe", **PROBED))["state"] == "Armed"
    folder = session_dir(target_tmp)
    deadline = time.monotonic() + 5
    while folder.exists():  # the agent may write a status in between
        assert time.monotonic() < deadline
        shutil.rmtree(folder, ignore_errors=True)
    removed = await call(client, "remove_probe", probeId="p1")
    # Removed when the removal noticed it first, Failed when the background pass did.
    assert removed["state"] == "Ended" and removed["endReason"] in ("Removed", "Failed")
    again = await call(client, "set_probe", **PROBED)
    assert (again["probeId"], again["state"]) == ("p2", "Armed")
    assert session_dir(target_tmp) != folder
    assert await call(client, "close_session") == "closed"


# --- without the agent: the server's own checks ---------------------------------------


async def test_the_probe_tools_are_listed_with_their_hints(client):
    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(tools) >= PROBE_TOOLS
    assert (
        tools["list_probes"].annotations.read_only_hint and tools["get_captures"].annotations.read_only_hint
    )
    assert (
        tools["remove_probe"].annotations.idempotent_hint
        and not tools["remove_probe"].annotations.destructive_hint
    )
    assert (
        not tools["set_probe"].annotations.read_only_hint
        and not tools["set_probe"].annotations.idempotent_hint
    )
    status = await call(client, "session_status")
    assert status["capabilities"]["probes"] == {"available": True}
    assert await listed(client) == []
    assert await call(client, "get_captures") == {"items": [], "nextSeq": 0, "dropped": 0, "ended": True}


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"file": "a.py"}, "Pass content"),
        ({"file": "", "line": 3}, "file must be one line"),
        ({"file": "a.py", "content": "a\nb"}, "content must be one line"),
        ({"file": "a.py", "content": "   "}, "not only spaces"),
        ({"file": "a.py", "line": 0}, "line must be 1 or greater"),
        ({"file": "a.py", "line": 3, "maxCaptures": 1001}, "maxCaptures must be between 1 and 1000"),
        ({"file": "a.py", "line": 3, "intervalMs": 99}, "intervalMs must be between 100"),
        ({"file": "a.py", "line": 3, "ttlMs": 3_600_001}, "ttlMs must be between 1 and 3600000"),
        ({"file": "a.py", "line": 3, "timeoutMs": -1}, "timeoutMs must be between 0"),
    ],
)
async def test_parameters_out_of_range_are_refused_before_anything_is_sent(
    client, target, arguments, message
):
    assert message in await error(client, "set_probe", **arguments)
    assert target.scripts == []


async def test_get_captures_parameters_are_checked(client):
    assert "afterSeq must be 0 or greater" in await error(client, "get_captures", afterSeq=-1)
    assert "max must be between 1 and 1000" in await error(client, "get_captures", max=0)
    assert "timeoutMs must be between 0" in await error(client, "get_captures", timeoutMs=600_001)
    assert "There is no probe 'p9' in this session (probes: none)." in await error(
        client, "get_captures", probeId="p9"
    )


async def test_an_older_target_reports_and_refuses_probes_with_the_same_reason(procfs, target, target_tmp):
    async with connect(procfs, target, target_tmp, version="3.12.8") as client:
        session = await call(client, "attach", pid=7)
        reason = session["capabilities"]["probes"]["reason"]
        assert reason == "Line probes need CPython 3.14 or newer; this target runs 3.12.8."
        assert (await error(client, "set_probe", file="a.py", line=1)).endswith(reason)


@pytest.mark.parametrize(
    ("check", "detail"),
    [
        (
            (SETUP_FAILED, "pyvoyant.peer: entering the filesystem of process 7 failed: Permission denied\n"),
            "entering the filesystem of process 7 failed: Permission denied.",
        ),
        ((3, ""), "the target's interpreter cannot schedule scripts (sys.remote_exec needs CPython 3.14+)."),
        (TimeoutError(), "the injection gave no answer in 15 s."),
    ],
)
async def test_without_a_working_helper_probes_are_unavailable_and_say_why(
    procfs, target, target_tmp, check, detail
):
    async def checking(pid, start_ticks, script, python_version):
        if isinstance(check, BaseException):
            raise check
        return check

    async with connect(procfs, checking, target_tmp) as client:
        probes = (await call(client, "attach", pid=7))["capabilities"]["probes"]
        assert probes["available"] is False
        assert probes["reason"].startswith("The helper that installs probes cannot run: " + detail)
        assert target.scripts == []  # asking is not injecting


async def test_a_target_built_without_remote_debugging_has_no_probes_and_says_so(procfs, target_tmp):
    async def checking(pid, start_ticks, script, python_version):
        return REMOTE_DEBUG_NOT_BUILT, ""

    async with connect(procfs, checking, target_tmp) as client:
        probes = (await call(client, "attach", pid=7))["capabilities"]["probes"]
        assert probes == {
            "available": False,
            "reason": "Line probes need remote debugging: the target's interpreter was built without "
            "remote debugging (--without-remote-debug).",
        }


async def test_set_probe_checks_again_a_probes_capability_refused_at_attach(procfs, target, target_tmp):
    # set_probe used to refuse with the reason attach stored, without checking again,
    # until the caller happened to call session_status. A refusal fails with the reason
    # true now, and a probe is set once the helper answers. No session_status in between.
    answers = [
        (SETUP_FAILED, "pyvoyant.peer: entering the filesystem of process 7 failed: Permission denied\n"),
        (3, ""),
        (0, ""),
    ]
    checks = 0

    async def checking(pid, start_ticks, script, python_version):
        nonlocal checks
        if not script:
            checks += 1
            return answers[min(checks, len(answers)) - 1]
        return await target(pid, start_ticks, script, python_version)

    async with connect(procfs, checking, target_tmp) as client:
        at_attach = (await call(client, "attach", pid=7))["capabilities"]["probes"]
        assert "Permission denied" in at_attach["reason"]

        refused = await error(client, "set_probe", file="a.py", line=1, timeoutMs=0)
        now = (await call(client, "attach", pid=7))["capabilities"]["probes"]  # as last checked
        assert checks == 2
        assert "sys.remote_exec needs CPython 3.14+" in now["reason"]
        assert refused.endswith(now["reason"])

        target.deferred = True
        probe = await call(client, "set_probe", file="a.py", line=1, timeoutMs=0)
        assert probe["state"] == "Pending"
        assert checks == 3
        assert (await call(client, "attach", pid=7))["capabilities"]["probes"] == {"available": True}

        await call(client, "set_probe", file="a.py", line=2, timeoutMs=0)
        assert checks == 3  # an available capability is not checked again
        await call(client, "close_session")


def _inject(script: str, remote_debug: bool, raised: str | None) -> int:
    """Runs the injector script with the interpreter's remote debugging replaced as told."""
    stand_in = (
        "import sys\n"
        f"sys.is_remote_debug_enabled = lambda: {remote_debug}\n"
        "def remote_exec(pid, path):\n"
        f"    if {raised!r} is not None:\n"
        f"        raise RuntimeError({raised!r})\n"
        "sys.remote_exec = remote_exec\n"
        "exec(compile(INJECT, '<inject>', 'exec'))\n"
    )
    wrapper = f"INJECT = {INJECT!r}\n" + stand_in
    return subprocess.run([sys.executable, "-I", "-S", "-c", wrapper, "7", script], check=False).returncode


@pytest.mark.parametrize(
    ("script", "remote_debug", "raised", "code"),
    [
        ("", True, None, 0),  # the capability check: nothing is injected
        ("", False, None, REMOTE_DEBUG_NOT_BUILT),
        ("/tmp/loader.py", True, None, 0),
        ("/tmp/loader.py", True, "Remote debugging support has not been compiled in", REMOTE_DEBUG_NOT_BUILT),
        (
            "/tmp/loader.py",
            True,
            "Remote debugging is not enabled in the remote process",
            REMOTE_DEBUG_DISABLED,
        ),
        ("/tmp/loader.py", True, "something else", 5),
    ],
)
def test_the_injector_tells_a_build_without_remote_debugging_from_a_target_that_turned_it_off(
    script, remote_debug, raised, code
):
    assert _inject(script, remote_debug, raised) == code


@posix_only
async def test_a_target_without_a_usable_tmp_has_no_probes(procfs, target, tmp_path):
    def nowhere(pid, start_ticks):
        raise ToolFailure("The target's /tmp could not be opened: No such file or directory.")

    stacks = StackReader(FakePySpy(text=TEXT_DUMP.replace("3.12.8", "3.14.0")))
    manager = ProbeManager(procfs, Redactor(), injector=target, locator=nowhere)
    server = build_server(
        "observe", procfs=procfs, stacks=stacks, tasks=TaskReader(FakeTaskHelper()), probes=manager
    )
    async with Client(server) as client:
        probes = (await call(client, "attach", pid=7))["capabilities"]["probes"]
        assert probes == {
            "available": False,
            "reason": "The target's /tmp could not be opened: No such file or directory.",
        }
    unreachable = tmp_path / "closed"
    unreachable.mkdir(mode=0o700)
    owner = os.stat(unreachable)
    place = Place(os.open(unreachable, os.O_RDONLY | os.O_DIRECTORY), 4321, 4321, ())
    try:
        assert unusable(place) == "The target's user cannot enter its own /tmp, where probes exchange files."
        assert unusable(Place(place.parent, owner.st_uid, 4321, ())) is None
        assert unusable(Place(place.parent, 4321, 4321, (owner.st_gid,))) is not None
    finally:
        os.close(place.parent)


@posix_only
async def test_a_tmp_removed_after_the_attach_fails_set_probe_and_leaves_no_probe(procfs, target, tmp_path):
    def vanishing(pid, start_ticks):
        folder = tmp_path / "tmp"
        folder.mkdir(exist_ok=True)
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        folder.rmdir()  # removed by the target between the check and the use
        return Place(descriptor, os.getuid(), os.getgid(), (), str(folder))

    async with connect(procfs, target, None, locate=vanishing) as client:
        assert (await call(client, "attach", pid=7))["capabilities"]["probes"] == {"available": True}
        message = await error(client, "set_probe", **PROBED)
        assert message.endswith(
            "The probe directory could not be made in the target's /tmp: No such file or directory."
        )
        assert await listed(client) == []
        assert not target.scripts


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            (SETUP_FAILED, "pyvoyant.peer: process 7 has exited\n"),
            "the injection could not be made: process 7 has exited",
        ),
        ((SETUP_FAILED, ""), "the injection could not be made: the helper could not be started"),
        ((3, ""), "the target's interpreter cannot schedule scripts (sys.remote_exec needs CPython 3.14+)"),
        ((4, "text the target wrote"), "remote debugging is disabled in the target"),
        (
            (6, ""),
            "the server may not write to the target's memory (where the kernel's Yama module restricts "
            "tracing, only a server running the target's CPython version, with CAP_SYS_PTRACE, may)",
        ),
        ((1, ""), "the injection failed (exit code 1)"),
        (TimeoutError(), "the injection gave no answer in 15 s"),
    ],
)
async def test_a_failed_injection_fails_the_waiting_probes_in_the_servers_words(
    client, target, answer, message
):
    target.answer = answer
    failed = await call(client, "set_probe", file="a.py", line=3)
    assert (failed["state"], failed["endReason"], failed["error"]) == ("Ended", "Failed", message)


def status_file(folder: Path, probe_id: str, **fields) -> None:
    shown = {
        "probeId": probe_id,
        "state": "Armed",
        "file": "/srv/app.py",
        "line": 3,
        "functions": ["f"],
        **fields,
    }
    (folder / f"probe-{probe_id}.json").write_text(json.dumps(shown), encoding="utf-8")


def capture_row(probe_id: str = "p1", **fields) -> dict:
    row = {
        "probeId": probe_id,
        "time": 1_765_000_000.25,
        "osThreadId": 11,
        "threadName": "MainThread",
        "function": "f",
        "file": "/srv/app.py",
        "line": 3,
        "locals": [{"name": "n", "value": "1", "argument": True}],
        "stack": [{"function": "f", "file": "/srv/app.py", "line": 3}],
    }
    row.update(fields)
    return row


def capture_file(folder: Path, probe_id: str, number: int, rows: list) -> None:
    text = "".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows)
    (folder / f"cap-{probe_id}-{number:06d}.jsonl").write_text(text, encoding="utf-8")


def take(folder: Path) -> list[str]:
    """Takes the waiting requests, as the agent does, and returns their probe ids."""
    taken = []
    for request in sorted(folder.glob("req-*.json")):
        request.unlink()
        taken.append(request.stem[4:])
    return taken


async def until_ended(client) -> dict:
    deadline = time.monotonic() + 10
    while not (page := await call(client, "get_captures", timeoutMs=500))["ended"]:
        assert time.monotonic() < deadline
    return page


async def test_what_the_target_writes_back_is_checked_and_bounded(client, target, target_tmp):
    def armed(folder):
        status_file(folder, "p1", installMs=1.5)
        capture_file(
            folder,
            "p1",
            1,
            [
                capture_row(
                    locals=[{"name": "password", "value": "s3cr3t"}, {"name": "n", "value": "x" * 5000}]
                ),
                "not json",
                capture_row(probeId="p2"),
                capture_row(time="yesterday"),
                capture_row(locals=[{"name": "v", "value": "\x00" * 1000} for _ in range(50)]),
                capture_row(stack=[{"function": "f", "file": "/srv/app.py", "line": -1}]),
                # Four bytes a character: even cut short, fifty of these exceed one capture.
                capture_row(
                    locals=[
                        {"name": "short", "value": "1"},
                        *[{"name": "\U0001f600" * 300, "value": "\U0001f600" * 900}] * 49,
                    ]
                ),
                capture_row(locals="not a list"),
                capture_row(threadName=None, localsTruncated=True),
            ],
        )
        (folder / "cap-p1-000002.jsonl").symlink_to("/etc/passwd")
        (folder / "probe-p9.json").write_text("{}", encoding="utf-8")
        capture_file(folder, "p9", 1, [capture_row(probeId="p9")])  # a probe this session never set
        (folder / "agent.json").write_text("not json", encoding="utf-8")

    target.instead = armed
    probe = await call(client, "set_probe", file="app.py", line=3)
    assert (probe["state"], probe["installMs"], probe["file"]) == ("Armed", 1.5, "/srv/app.py")
    page = await call(client, "get_captures", timeoutMs=2000)
    first, shrunk, fewer, bare = page["items"]
    assert "threadName" not in bare and bare["localsTruncated"] is True
    assert first["locals"][0] == {"name": "password", "value": "<redacted>"}  # checked again here
    assert first["locals"][1]["value"] == "x" * agent.MAX_VALUE + "...<cut>"
    assert first["time"] == "2025-12-06T05:46:40.250Z"
    for capture in (shrunk, fewer):
        assert len(json.dumps(capture, ensure_ascii=False).encode()) <= 64 * 1024
    assert all(v["value"].endswith("...<cut>") for v in shrunk["locals"])
    assert "localsTruncated" not in shrunk and len(shrunk["locals"]) == 50
    assert fewer["localsTruncated"] is True and 1 < len(fewer["locals"]) < 50
    assert fewer["locals"][0] == {"name": "short", "value": "1"}  # short values are kept whole
    assert page["dropped"] == 5  # the lines that were not captures of this probe
    assert page["nextSeq"] == 9
    assert not [name for name in os.listdir(session_dir(target_tmp)) if name.startswith("cap-")]


async def test_statuses_written_by_the_target_are_checked(client, target):
    def write(folder):
        status_file(folder, "p1", state="Sleeping")
        status_file(folder, "p2", captured="many")
        status_file(folder, "p3", line=0, functions=[1], installMs=-1, file=7)
        status_file(folder, "p4", state="Ended", endReason="Exploded", error="x" * 900)
        (folder / "probe-p5.json").write_text("x" * 70_000, encoding="utf-8")
        status_file(folder, "p6", probeId="p1")

    target.instead = write
    for _ in range(6):
        await call(client, "set_probe", file="app.py", line=3, timeoutMs=0)
    deadline = time.monotonic() + 5
    while (probes := {p["probeId"]: p for p in await listed(client)})["p4"]["state"] != "Ended":
        assert time.monotonic() < deadline
    assert probes["p3"]["state"] == "Armed" and probes["p3"]["line"] == 3 and probes["p3"]["functions"] == []
    assert "installMs" not in probes["p3"] and probes["p3"]["file"] == "app.py"
    assert (probes["p4"]["endReason"], len(probes["p4"]["error"])) == ("Failed", 500 + len("...<cut>"))
    for pending in ("p1", "p2", "p5", "p6"):
        assert probes[pending]["state"] == "Pending"
    for number in range(1, 7):
        await call(client, "remove_probe", probeId=f"p{number}")


async def test_the_server_keeps_the_latest_captures_and_counts_the_rest(client, target, target_tmp):
    def burst(folder):
        for request in folder.glob("req-*.json"):  # taken, as the agent does
            probe_id = request.stem[4:]
            request.unlink()
            count, dropped = (MAX_HELD, 0) if probe_id == "p1" else (5, 3)
            status_file(
                folder,
                probe_id,
                state="Ended",
                endReason="MaxCaptures",
                captured=count + dropped,
                written=count,
                dropped=dropped,
            )
            capture_file(folder, probe_id, 1, [capture_row(probe_id) for _ in range(count)])

    target.instead = burst
    assert (await call(client, "set_probe", file="app.py", line=3, maxCaptures=MAX_HELD))["state"] == "Ended"
    await call(client, "set_probe", file="app.py", line=3, maxCaptures=8)
    # p1: 1000 collected (seq 1..1000); p2: 5 more (1001..1005) evict p1's first 5, then
    # 3 dropped in the target (1006..1008).
    page = await call(client, "get_captures", max=100)
    assert (page["items"][0]["seq"], len(page["items"]), page["nextSeq"]) == (6, 100, 105)
    assert (page["dropped"], page["ended"]) == (5, False)
    tail = await call(client, "get_captures", afterSeq=1000, max=3)
    assert ([c["seq"] for c in tail["items"]], tail["nextSeq"], tail["dropped"]) == (
        [1001, 1002, 1003],
        1003,
        0,
    )
    assert tail["ended"] is False  # cut: more items follow
    last = await call(client, "get_captures", probeId="p2", afterSeq=1003)
    assert ([c["seq"] for c in last["items"]], last["nextSeq"], last["dropped"], last["ended"]) == (
        [1004, 1005],
        1008,
        3,
        True,
    )
    assert await call(client, "get_captures", afterSeq=1008) == {
        "items": [],
        "nextSeq": 1008,
        "dropped": 0,
        "ended": True,
    }


async def test_a_page_stays_under_the_result_limit(client, target):
    def big(folder):
        status_file(folder, "p1", state="Ended", endReason="MaxCaptures", captured=10, written=10)
        wide = [{"name": f"v{n}", "value": "y" * 1000} for n in range(50)]
        capture_file(folder, "p1", 1, [capture_row(locals=wide) for _ in range(10)])

    target.instead = big
    await call(client, "set_probe", file="app.py", line=3)
    page = await call(client, "get_captures", max=10)
    assert 1 <= len(page["items"]) < 10 and page["nextSeq"] == page["items"][-1]["seq"]
    assert page["ended"] is False


async def test_captures_deleted_by_someone_else_are_counted_as_dropped(client, target):
    def ended(folder):
        status_file(folder, "p1", state="Ended", endReason="Expired", captured=4, written=4)

    target.instead = ended
    await call(client, "set_probe", file="app.py", line=3)
    deadline = time.monotonic() + 5
    while not (page := await call(client, "get_captures", timeoutMs=500))["ended"]:
        assert time.monotonic() < deadline
    assert (page["items"], page["dropped"]) == ([], 4)


async def test_an_agent_of_another_version_fails_the_waiting_probes(client, target):
    def other(folder):
        (folder / "agent.json").write_text(json.dumps({"runs": 1, "error": "another version is loaded"}))

    target.instead = other
    failed = await call(client, "set_probe", file="app.py", line=3)
    assert failed["error"] == (
        "another release of PyVoyant loaded its probe agent in this target; "
        "probes need that release, or a restart of the target"
    )


@needs_monitoring
async def test_an_agent_left_by_another_release_refuses_this_servers_requests(client, target):
    agent.VERSION = "0123456789abcdef"  # what the loader of an older release set (undone by the fixture)
    failed = await call(client, "set_probe", **PROBED)
    assert (failed["state"], failed["endReason"]) == ("Ended", "Failed")
    assert failed["error"].startswith("another release of PyVoyant loaded its probe agent")
    assert not agent._probes


async def test_a_timeout_of_get_captures_is_a_result(client, target):
    target.instead = lambda folder: status_file(folder, "p1")
    await call(client, "set_probe", file="app.py", line=3)
    started = time.monotonic()
    page = await call(client, "get_captures", timeoutMs=300)
    assert page == {"items": [], "nextSeq": 0, "dropped": 0, "ended": False}
    assert time.monotonic() - started >= 0.29
    still = await call(client, "remove_probe", probeId="p1")
    assert still["state"] == "Removing"  # nothing in the target answers: it ends at its limits
    message = await call(client, "close_session")
    assert message.startswith("closed; probes that could not be removed yet: p1 (until ")


# --- what a hostile target can claim, and how far it gets ------------------------------


async def test_counts_a_target_claims_are_clamped_to_what_the_probe_allows(client, target):
    def absurd(folder):
        for probe_id in take(folder):
            claims = {"written": 10**12} if probe_id == "p1" else {"dropped": 2**62}
            status_file(folder, probe_id, state="Ended", endReason="MaxCaptures", captured=10**15, **claims)

    target.instead = absurd
    started = time.monotonic()
    for _ in range(2):
        await call(client, "set_probe", file="app.py", line=3, maxCaptures=5)
    page = await until_ended(client)
    assert time.monotonic() - started < 5
    # p1: 5 written (no more can be), none collected, so 5 dropped; p2: 5 dropped.
    assert (page["items"], page["dropped"], page["nextSeq"]) == ([], 10, 10)
    assert [probe["captured"] for probe in await listed(client)] == [5, 5]


async def test_rows_beyond_max_captures_are_ignored_and_bad_ones_are_counted(client, target, target_tmp):
    def alternating(folder):
        take(folder)
        status_file(folder, "p1", state="Ended", endReason="MaxCaptures", captured=6, written=6)
        row = json.dumps(capture_row())
        capture_file(folder, "p1", 1, [row, "x"] * (4 * 1024 * 1024 // (len(row) + 3)))

    target.instead = alternating
    await call(client, "set_probe", file="app.py", line=3, maxCaptures=6)
    page = await until_ended(client)
    assert [capture["seq"] for capture in page["items"]] == [1, 3, 5]
    assert (page["dropped"], page["nextSeq"]) == (3, 6)
    assert not list(session_dir(target_tmp).glob("cap-*"))


def test_drops_are_kept_as_a_bounded_number_of_ranges(procfs):
    session = ProbeSession(7, 5000, procfs, None, None, Redactor())
    probe = Probe("p1", "app.py", 3, 1000, time.time() + 60)
    session.probes["p1"] = probe
    session._drop(probe, 10**15)  # one booking whatever the count: never one entry per seq
    for _ in range(3 * DROP_RANGES):
        session._seq += 1  # a capture in between keeps each drop apart
        session._drop(probe, 2)
    assert len(session._drops["p1"]) == DROP_RANGES
    assert session._dropped(None, 0, session._seq) == 10**15 + 6 * DROP_RANGES
    last = session._seq
    assert session._dropped("p1", last - 5, last) == 4  # recent ranges stay exact
    assert session._dropped("p1", last, last) == 0


async def test_a_probe_the_target_never_answers_for_ends_after_its_expiry(client, target, monkeypatch):
    monkeypatch.setattr("pyvoyant.probes.END_GRACE_SECONDS", 0.2)

    def lost(folder):  # taken, then nothing more arrives; p2 only says that it is armed
        if "p2" in take(folder):
            status_file(folder, "p2")

    target.instead = lost
    first = await call(client, "set_probe", file="app.py", content="x = 1", ttlMs=300, timeoutMs=0)
    assert first["state"] == "Pending" and "line" not in first
    await until_ended(client)
    (shown,) = await listed(client)
    assert (shown["state"], shown["endReason"]) == ("Ended", "Expired")
    # The lost answer does not hold back the next injection.
    assert (await call(client, "set_probe", file="app.py", line=3, ttlMs=1000))["state"] == "Armed"
    assert len(target.scripts) == 2
    removed = await call(client, "remove_probe", probeId="p2")  # never answered either
    assert (removed["state"], removed["endReason"]) == ("Ended", "Removed")


async def test_a_request_taken_after_a_withdrawal_ends_the_pending_injection(client, target, target_tmp):
    target.deferred = True
    await call(client, "set_probe", file="app.py", line=3, timeoutMs=0)
    deadline = time.monotonic() + 5
    while not target.waiting:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)
    await call(client, "remove_probe", probeId="p1")  # withdrawn: its loader is still to run
    await call(client, "set_probe", file="app.py", line=3, timeoutMs=0)
    target.waiting.clear()
    assert take(session_dir(target_tmp)) == ["p2"]  # the loader ran; nothing it wrote back arrived
    await call(client, "set_probe", file="app.py", line=3, timeoutMs=0)
    while len(target.scripts) < 2:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def test_a_request_larger_than_the_agent_accepts_is_refused(procfs, target, target_tmp):
    async with connect(procfs, target, target_tmp, redactor=Redactor(("k" * 300_000,))) as client:
        await call(client, "attach", pid=7)
        assert "The probe request is larger than 256 KiB" in await error(
            client, "set_probe", file="a.py", line=3
        )
        assert await listed(client) == [] and target.scripts == []


async def test_a_deleted_directory_ends_its_probes_and_the_next_probe_gets_a_new_one(
    client, target, target_tmp
):
    def answer(folder):
        for probe_id in take(folder):
            if probe_id == "p1":
                status_file(folder, "p1", captured=3, written=3)  # none collected yet
            else:
                status_file(folder, probe_id, state="Ended", endReason="Expired")

    target.instead = answer
    assert (await call(client, "set_probe", file="app.py", line=3))["state"] == "Armed"
    folder = session_dir(target_tmp)
    shutil.rmtree(folder)
    page = await until_ended(client)
    (shown,) = await listed(client)
    assert shown["endReason"] == "Failed"
    assert shown["error"] == "the probe's directory in the target was deleted"
    assert (page["items"], page["dropped"]) == ([], 3)
    assert (await call(client, "set_probe", file="app.py", line=3))["state"] == "Ended"
    assert session_dir(target_tmp) != folder


async def test_removing_a_probe_whose_directory_was_deleted_ends_it(client, target, target_tmp, monkeypatch):
    target.instead = lambda folder: (take(folder), status_file(folder, "p1"))
    assert (await call(client, "set_probe", file="app.py", line=3))["state"] == "Armed"
    monkeypatch.setattr("pyvoyant.probes.POLL_SECONDS", 60)  # no pass notices it first
    await asyncio.sleep(0.3)  # the pass already waiting for its 0.1 s
    shutil.rmtree(session_dir(target_tmp))
    removed = await call(client, "remove_probe", probeId="p1")
    assert (removed["state"], removed["endReason"]) == ("Ended", "Removed")
    assert await call(client, "close_session") == "closed"


async def test_closing_after_the_directory_was_deleted_says_closed(client, target, target_tmp, monkeypatch):
    monkeypatch.setattr("pyvoyant.probes.POLL_SECONDS", 60)  # no pass notices it first
    target.deferred = True
    await call(client, "set_probe", file="app.py", line=3, timeoutMs=0)
    deadline = time.monotonic() + 5
    while not target.waiting:
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)
    shutil.rmtree(session_dir(target_tmp))
    assert await call(client, "close_session") == "closed"
    target.waiting.clear()  # its loader is gone with the directory


async def test_closing_during_an_injection_keeps_the_loader(procfs, target_tmp):
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow(pid, start_ticks, script, python_version):
        if script:
            started.set()
            await finish.wait()
        return 0, ""

    async with connect(procfs, slow, target_tmp) as client:
        await call(client, "attach", pid=7)
        await call(client, "set_probe", file="app.py", line=3, timeoutMs=0)
        await asyncio.wait_for(started.wait(), 5)
        assert await call(client, "close_session") == "closed"
        # The helper may have scheduled the loader already: it must find its file.
        names = {path.name for path in session_dir(target_tmp).iterdir()}
        assert {"loader.py", "agent.py", "closed"} <= names
        finish.set()


async def test_a_directory_planted_as_a_request_does_not_flood_the_log(client, target, monkeypatch, caplog):
    monkeypatch.setattr("pyvoyant.probes.END_GRACE_SECONDS", 0.2)
    caplog.set_level(logging.ERROR, logger="pyvoyant")

    def plant(folder):
        (folder / "req-p1.json").unlink()
        (folder / "req-p1.json").mkdir()

    target.instead = plant
    await call(client, "set_probe", file="app.py", line=3, ttlMs=300, timeoutMs=0)
    await until_ended(client)
    (shown,) = await listed(client)
    assert shown["endReason"] == "Expired"
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_a_pass_that_keeps_failing_is_logged_once_and_backs_off(client, target, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="pyvoyant")
    passes = []

    async def broken(self, exchange):
        passes.append(time.monotonic())
        raise OSError("a pass failed")

    monkeypatch.setattr(ProbeSession, "_collect", broken)
    await call(client, "set_probe", file="app.py", line=3, timeoutMs=0)
    async with asyncio.timeout(15):
        while len(passes) < 4:
            await asyncio.sleep(0.05)
    assert len([record for record in caplog.records if record.levelno >= logging.ERROR]) == 1
    gaps = [later - earlier for earlier, later in itertools.pairwise(passes[:4])]
    # 0.2, 0.4, 0.8 s apart at least, not every 0.1 s: a slow machine only stretches them.
    # A timer may fire up to one clock tick early (15.6 ms on Windows).
    assert all(gap >= least - 0.02 for gap, least in zip(gaps, (0.2, 0.4, 0.8), strict=True)), gaps


async def test_list_probes_is_a_page_within_the_result_limit(client, target):
    wide = ["\U0001f600" * 300] * 20  # names the target claims: kept, each cut at 300 characters

    def ended(folder):
        for probe_id in take(folder):
            shown = {"probeId": probe_id, "state": "Ended", "endReason": "Expired", "functions": wide}
            (folder / f"probe-{probe_id}.json").write_text(
                json.dumps(shown, ensure_ascii=False), encoding="utf-8"
            )

    target.instead = ended
    for _ in range(15):
        await call(client, "set_probe", file="app.py", line=3)
    seen, offset, pages = [], 0, 0
    while True:
        result = await client.call_tool("list_probes", {"offset": offset})
        assert not result.is_error and len(result.content[0].text.encode()) <= 256 * 1024
        shown = json.loads(result.content[0].text)
        seen += [probe["probeId"] for probe in shown["items"]]
        pages += 1
        if not shown["truncated"]:
            break
        offset = shown["nextOffset"]
    assert pages > 1 and seen == [f"p{number}" for number in range(1, 16)]


class _RestartingProcfs:
    """A process that the debugger restarts: pid 7 ends, pid 8 takes its place."""

    def __init__(self):
        self.alive = {7: 5000}

    def start_ticks(self, pid):
        return self.alive.get(pid)


async def _until(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.02)


async def test_after_a_restart_the_new_process_counts_its_loader_runs_from_zero(tmp_path):
    folder = tmp_path / "tmp"
    folder.mkdir()
    procfs = _RestartingProcfs()
    target = Target()

    def old_process(directory):
        take(directory)
        status_file(directory, "p1")
        (directory / "agent.json").write_text(json.dumps({"version": AGENT_VERSION, "runs": 3}))

    target.instead = old_process
    session = ProbeSession(7, 5000, procfs, target, locator(folder), Redactor())
    try:
        first = await session.set_probe("app.py", None, 3, 20, 1000, 300000, 5000)
        assert first["state"] == "Armed"
        await _until(lambda: session._runs == 3)

        del procfs.alive[7]  # restart_debugging: the old process ends, a new one starts
        procfs.alive[8] = 6000
        await session.retarget(8, 6000)
        assert session.listed()[0]["endReason"] == "TargetExited"

        scheduled = []
        target.instead = scheduled.append  # the loader is scheduled; the main thread is busy
        await session.set_probe("app.py", None, 3, 20, 1000, 300000, 0)
        await _until(lambda: len(target.scripts) == 2)
        await session.remove("p2")  # withdrawn before the loader ran
        # The loader runs: the first run of the new process, which finds nothing to take.
        (scheduled[0] / "agent.json").write_text(json.dumps({"version": AGENT_VERSION, "runs": 1}))
        await _until(lambda: not session.loader_waiting)

        target.instead = lambda directory: (take(directory), status_file(directory, "p3"))
        third = await session.set_probe("app.py", None, 3, 20, 1000, 300000, 3000)
        assert third["state"] == "Armed", third  # a later probe is injected again
    finally:
        await session.close()


class _DebuggerThatCannotClose:
    """A debugger whose close fails, as when the kernel refuses pidfd_open (seccomp)."""

    kind = "launch"
    pending = False
    state = "Running"

    def check_close(self, terminate):
        pass

    async def close(self, *, terminate):
        raise PermissionError("pidfd_open refused")


async def test_a_debugger_that_fails_to_close_leaves_no_probes_and_no_session_behind(
    procfs, stacks, tasks, tmp_path
):
    probes = ProbeManager(procfs, Redactor(), Target(), locator(tmp_path))
    sessions = SessionManager("debug", procfs, stacks, tasks, probes)
    opened = []
    for number in (1, 2):
        session = Session(f"s{number}", 100 + number, 5000, "root", debugger=_DebuggerThatCannotClose())
        sessions._sessions[session.session_id] = session
        opened.append(sessions.probes(session))

    with pytest.raises(PermissionError):  # close_session reports the failure...
        await sessions.close("s1", None)
    assert opened[0].closed  # ...and the probes were closed all the same
    await sessions.close_all()  # at shutdown a failure does not stop the other sessions
    assert opened[1].closed and sessions.all() == []


async def test_a_loader_whose_run_was_never_reported_is_scheduled_again(tmp_path, monkeypatch):
    monkeypatch.setattr(probes_module, "REINJECT_FIRST_SECONDS", 0.3)
    folder = tmp_path / "tmp"
    folder.mkdir()
    target = Target()
    scheduled = []
    target.instead = scheduled.append  # scheduled; the main thread does not run Python yet
    session = ProbeSession(7, 5000, _RestartingProcfs(), target, locator(folder), Redactor())
    try:
        await session.set_probe("app.py", None, 3, 20, 1000, 300000, 0)
        await _until(lambda: len(target.scripts) == 1)
        await session.remove("p1")  # withdrawn before the loader ran
        # The loader then runs, finds nothing, and what it writes back is lost: from the
        # server's side nothing ever shows that it ran.
        assert session.loader_waiting

        def reports(directory):  # the next run's report arrives
            (directory / "agent.json").write_text(json.dumps({"version": AGENT_VERSION, "runs": 2}))

        target.instead = reports
        await _until(lambda: not session.loader_waiting)  # scheduled again, and seen to run
        assert len(target.scripts) == 2

        target.instead = lambda directory: (take(directory), status_file(directory, "p2"))
        later = await session.set_probe("app.py", None, 3, 20, 1000, 300000, 3000)
        assert later["state"] == "Armed", later  # later probes are installed again
    finally:
        await session.close()
