"""Both profiles on Windows, end to end: the server, the target and the debugger are real.

The server and its targets run as this test's user, the only case the server supports on
Windows (ADR-0005). Targets run the base interpreter, as an installed Python does; one
test starts its target through a venv's python.exe, a launcher whose child is the
interpreter, which is how most programs on Windows are started.
"""

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from pyvoyant.server import build_server

from .conftest import private

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="Windows end to end"),
    pytest.mark.usefixtures("without_coverage"),
]

if sys.platform == "win32":
    from pyvoyant import winapi

PYTHON = getattr(sys, "_base_executable", sys.executable)
APP = Path(__file__).parent / "targets" / "app.py"
SOURCE = APP.read_text(encoding="utf-8").splitlines()

needs_314 = pytest.mark.skipif(sys.version_info < (3, 14), reason="CPython 3.14 targets")

SERVICE = """\
import asyncio


def handle(order_id):
    secret_token = "not-a-real-secret"
    label = "order-" + str(order_id)
    work = sum(range(300_000))  # most of the main thread's time is spent here
    total = order_id * 2  # PROBED
    return total


async def worker(number):
    while True:
        handle(number)
        await asyncio.sleep(0.01)


async def main():
    print("ready", flush=True)
    await asyncio.gather(worker(1), worker(2))


asyncio.run(main())
"""


def marker(name: str) -> int:
    return next(number for number, row in enumerate(SOURCE, 1) if row.endswith(f"# {name}"))


@pytest.fixture(autouse=True)
def private_temp(tmp_path, monkeypatch):
    """The server's temporary folder, reachable by this user only: a user's own may not be,
    and then probes are not offered (exchange.unusable)."""
    folder = tmp_path / "temp"
    folder.mkdir()
    private(folder)
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.fixture
def script(tmp_path):
    path = tmp_path / "service.py"
    path.write_text(SERVICE, encoding="utf-8")
    return str(path)


@contextlib.contextmanager
def running(*argv: str, python: str = PYTHON):
    """A target that has said it is ready: its interpreter is loaded and its code runs."""
    process = subprocess.Popen([python, *argv], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert process.stdout.readline().strip() in (b"ready", b"app started")
        yield process
    finally:
        process.kill()
        process.wait()
        process.stdout.close()
        process.stderr.close()


@asynccontextmanager
async def server(profile: str = "observe"):
    async with Client(build_server(profile)) as client:
        yield client


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    text = result.content[0].text
    assert not result.is_error, f"{tool}: {text}"
    try:
        return json.loads(text)
    except ValueError:
        return text


def directories() -> set[str]:
    return {name for name in os.listdir(tempfile.gettempdir()) if name.startswith("pyvoyant-")}


def children(pid: int, marker_text: str) -> list[int]:
    processes = winapi.Processes()
    found = []
    for candidate in processes.pids():
        info = processes.read(candidate)
        if info is not None and info.parent_pid == pid and marker_text in (info.command_line or ""):
            found.append(candidate)
    return found


async def ended(pid: int, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if winapi.Processes().start_ticks(pid) is None:
            return True
        await anyio.sleep(0.1)
    return False


# --- observe -----------------------------------------------------------------------------------


async def test_only_the_interpreter_is_listed_as_python_not_the_venv_launcher(script, tmp_path):
    subprocess.run([PYTHON, "-m", "venv", "--without-pip", str(tmp_path / "venv")], check=True)
    with running(script, python=str(tmp_path / "venv" / "Scripts" / "python.exe")) as launcher:
        async with server() as client:
            listed = await call(client, "list_processes", pythonOnly=False)
    by_pid = {p["pid"]: p for p in listed}
    [interpreter] = [p for p in listed if p["parentPid"] == launcher.pid]
    assert interpreter["isPython"] is True and interpreter["name"].lower() == "python.exe"
    assert by_pid[launcher.pid]["isPython"] is False
    assert by_pid[os.getpid()]["user"] == interpreter["user"]


async def test_stacks_with_locals_are_read_without_stopping_the_target(script):
    with running(script) as target:
        async with server() as client:
            session = await call(client, "attach", pid=target.pid)
            assert session["capabilities"]["stacks"] == {"available": True}, session
            assert session["python"]["version"].startswith(f"{sys.version_info[0]}.{sys.version_info[1]}")
            assert session["startedAt"].endswith("Z")
            deadline = time.monotonic() + 15
            while True:  # the main thread is mostly asleep in the loop: catch it in handle
                stacks = await call(client, "get_stacks", locals=True)
                frames = stacks["items"][0]["frames"]
                if frames[0]["function"] == "handle" or time.monotonic() > deadline:
                    break
            assert frames[0]["function"] == "handle", frames
            values = {v["name"]: v["value"] for v in frames[0]["locals"]}
            assert values["secret_token"] == "<redacted>"
            assert stacks["items"][0]["osThreadId"] is not None
            assert await call(client, "close_session") == "closed"
        assert target.poll() is None


@needs_314
async def test_tasks_are_read_from_a_314_target(script):
    with running(script) as target:
        async with server() as client:
            session = await call(client, "attach", pid=target.pid)
            assert session["capabilities"]["tasks"] == {"available": True}, session
            tasks = await call(client, "list_tasks")
            functions = {frame["function"] for task in tasks["items"] for frame in task["coroutineStack"]}
            assert {"main", "worker"} <= functions, tasks
        assert target.poll() is None


@needs_314
async def test_a_probe_captures_in_a_running_process_and_closing_removes_its_directory(script):
    before = directories()
    with running(script) as target:
        async with server() as client:
            session = await call(client, "attach", pid=target.pid)
            assert session["capabilities"]["probes"] == {"available": True}, session
            probe = await call(
                client, "set_probe", file="service.py", content="total = order_id * 2  # PROBED"
            )
            assert probe["state"] == "Armed", probe
            assert probe["file"].lower() == script.lower() and probe["line"] == 8
            assert len(directories() - before) == 1
            page = await call(client, "get_captures", timeoutMs=10_000)
            values = {v["name"]: v["value"] for v in page["items"][0]["locals"]}
            assert values["secret_token"] == "<redacted>"
            assert values["label"] == repr("order-" + values["order_id"])
            assert await call(client, "close_session") == "closed"
        deadline = time.monotonic() + 15
        while directories() != before:  # the agent leaves at its next tick and removes it
            assert time.monotonic() < deadline, directories() - before
            time.sleep(0.1)
        assert target.poll() is None


@needs_314
@pytest.mark.parametrize(
    ("options", "reason"),
    [(["-X", "disable-remote-debug"], "(-X disable-remote-debug)")],
)
async def test_a_target_that_disabled_remote_debugging_has_no_probes(script, options, reason):
    with running(*options, script) as target:
        async with server() as client:
            probes = (await call(client, "attach", pid=target.pid))["capabilities"]["probes"]
    assert probes == {"available": False, "reason": f"Remote debugging is disabled in the target {reason}."}


@needs_314
async def test_a_target_that_disabled_remote_debugging_in_its_environment_fails_its_probe(script):
    # Another process's environment cannot be read on Windows: the probe is offered, and
    # the injection's own refusal says why it failed.
    environment = dict(os.environ, PYTHON_DISABLE_REMOTE_DEBUG="1")
    process = subprocess.Popen([PYTHON, script], stdout=subprocess.PIPE, env=environment)
    try:
        assert process.stdout.readline().strip() == b"ready"
        async with server() as client:
            session = await call(client, "attach", pid=process.pid)
            assert session["capabilities"]["probes"] == {"available": True}
            probe = await call(client, "set_probe", file="service.py", line=8, timeoutMs=10_000)
    finally:
        process.kill()
        process.wait()
        process.stdout.close()
    assert (probe["state"], probe["endReason"]) == ("Ended", "Failed"), probe
    assert probe["error"] == "remote debugging is disabled in the target"


# --- debug -------------------------------------------------------------------------------------


async def test_a_program_launched_through_a_venv_launcher_stops_at_a_breakpoint(tmp_path):
    subprocess.run([PYTHON, "-m", "venv", "--without-pip", str(tmp_path / "venv")], check=True)
    async with server("debug") as client:
        info = await call(
            client,
            "debug_launch",
            program=str(APP),
            args=["once"],
            python=str(tmp_path / "venv" / "Scripts" / "python.exe"),
            stopAtEntry=True,
        )
        await call(client, "set_breakpoint", file=str(APP), line=marker("PRICE_LINE"))
        stop = (await call(client, "continue", timeoutMs=30_000))["stop"]
        assert stop["line"] == marker("PRICE_LINE"), stop
        assert (await call(client, "evaluate", expression="items"))["result"] == "[1, 2, 0]"
        launched = info["pid"]
        assert await call(client, "close_session") == "closed"
        assert await ended(launched), "closing the session ends the launched program"


async def test_the_debugger_attaches_to_a_running_program_and_detaching_leaves_it_running(python=PYTHON):
    # On every CPython: on Windows debugpy injects a DLL of its own before 3.14.
    with running(str(APP), "forever", python=python) as target:
        async with server("debug") as client:
            info = await call(client, "debug_attach", pid=target.pid)
            assert (info["mode"], info["state"]) == ("Debug", "Running"), info
            await call(client, "set_breakpoint", file=str(APP), line=marker("FOREVER_LINE"))
            stop = (await call(client, "wait_for_any_stop", timeoutMs=30_000))["stop"]
            assert stop["line"] == marker("FOREVER_LINE")
            await call(client, "clear_all_breakpoints")
            await call(client, "continue", timeoutMs=300)
            assert await call(client, "close_session") == "closed"
        await anyio.sleep(0.5)
        assert target.poll() is None, "detaching left the process running"


async def test_children_of_an_attached_process_run_and_still_do_after_the_detach(tmp_path):
    # The Linux twin is in test_debug_profile.py.
    ran = [tmp_path / "subprocess.ran", tmp_path / "multiprocessing.ran"]

    async def children_run():
        for child in ran:
            child.unlink(missing_ok=True)
            child.with_suffix(".ask").touch()
        await settled(lambda: all(child.exists() for child in ran))
        return [child.stem for child in ran if child.exists()]

    with running(str(APP.with_name("parent.py")), str(tmp_path)) as target:
        async with server("debug") as client:
            info = await call(client, "debug_attach", pid=target.pid)
            assert (info["mode"], info["state"]) == ("Debug", "Running"), info
            assert await children_run() == ["subprocess", "multiprocessing"]
            assert await call(client, "close_session") == "closed"
            assert await children_run() == ["subprocess", "multiprocessing"]
        assert target.poll() is None


TICKING = """\
import sys, time
print("ready", flush=True)
while True:
    with open(sys.argv[1], "a") as ticks:
        ticks.write("tick\\n")
    time.sleep(0.05)
"""


async def test_a_debugger_that_goes_away_leaves_the_session_faulted_and_the_target_running(tmp_path):
    # The Linux twin is in test_debug_profile.py. On every CPython, as the attach above.
    ticks = tmp_path / "ticks"
    with running("-c", TICKING, str(ticks)) as target:
        async with server("debug") as client:
            await call(client, "debug_attach", pid=target.pid)
            await call(client, "pause")
            stop = (await call(client, "wait_for_any_stop", timeoutMs=30_000))["stop"]
            assert stop["reason"] == "Pause", stop
            [adapter] = children(os.getpid(), "debugpy.adapter")
            held = ticks.stat().st_size
            await anyio.sleep(0.5)
            assert ticks.stat().st_size == held, "the target is held stopped"
            assert winapi.kill(adapter, winapi.Processes().start_ticks(adapter))
            status = await status_until(client, lambda status: status["state"] == "Faulted")
            assert status["state"] == "Faulted", status
            assert "connection to the debugger ended" in status["message"]
            assert "lost its connection" in await error(client, "get_threads")
            runs = await settled(lambda: ticks.stat().st_size > held)
            assert runs, "without its debugger the target runs again"
            assert await call(client, "close_session") == "closed"
        assert target.poll() is None


async def error(client, tool, **arguments) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error, f"{tool} did not fail: {result.content[0].text}"
    return result.content[0].text


async def status_until(client, check, seconds: float = 30.0):
    deadline = time.monotonic() + seconds
    while True:
        status = await call(client, "session_status")
        if check(status) or time.monotonic() > deadline:
            return status
        await anyio.sleep(0.2)


async def settled(check, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            return False
        await anyio.sleep(0.1)
    return True


async def test_a_server_that_dies_takes_its_adapter_and_its_launched_program_with_it():
    command = StdioServerParameters(
        command=sys.executable, args=["-m", "pyvoyant", "--profile", "debug"], env=dict(os.environ)
    )
    seen: dict[str, int] = {}
    with contextlib.suppress(Exception):  # the client finds its server gone
        async with Client(command) as client:
            launched = await call(client, "debug_launch", program=str(APP), args=["forever"], python=PYTHON)
            seen["program"] = launched["pid"]
            # A venv's python.exe is a launcher with the same command line as its child: the
            # server is the one that started the adapter.
            [(seen["server"], seen["adapter"])] = [
                (pid, adapter)
                for pid in children_of_tree(os.getpid())
                if "--profile" in command_line(pid)
                for adapter in children(pid, "debugpy")
            ]
            assert winapi.kill(seen["server"], winapi.Processes().start_ticks(seen["server"]))
            await asyncio.sleep(1)
    assert {"program", "server", "adapter"} <= set(seen), seen
    assert await ended(seen["adapter"]), "the adapter outlived its server"
    assert await ended(seen["program"]), "the launched program outlived its server"


def command_line(pid: int) -> str:
    info = winapi.Processes().read(pid)
    return (info.command_line or "") if info is not None else ""


def children_of_tree(root: int) -> list[int]:
    """Every process below ``root`` (the stdio client may put a launcher in between)."""
    processes = winapi.Processes()
    parents = {pid: info.parent_pid for pid in processes.pids() if (info := processes.read(pid))}
    below, frontier = [], [root]
    while frontier:
        parent = frontier.pop()
        for pid, of in parents.items():
            if of == parent and pid not in below:
                below.append(pid)
                frontier.append(pid)
    return below
