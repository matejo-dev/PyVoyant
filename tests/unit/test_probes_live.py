"""Line probes injected for real into other processes of this container.

The whole chain runs: the server started in this process, py-spy and the task reader
at attach, the peer launcher, the target's own interpreter calling sys.remote_exec, the
loader and the agent inside the target. Needs CPython 3.14 (the targets run this
interpreter) and root with CAP_SYS_PTRACE on Linux, which is how CI runs the unit tests.
"""

import itertools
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

from pyvoyant.server import build_server

from .conftest import read_line
from .test_peer_switch import TARGET_USER, _can_enter_other_users_processes

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 14) or not _can_enter_other_users_processes(),
    reason="needs CPython 3.14 and root with CAP_SYS_PTRACE on Linux",
)

SERVICE = """\
import sys, time


def handle(order_id):
    secret_token = "not-a-real-secret"
    label = "order-" + str(order_id)
    total = order_id * 2  # PROBED
    return total


print("ready", flush=True)
time.sleep(float(sys.argv[1]))  # a main thread busy in one long call, or not
number = 0
while True:
    number += 1
    handle(number)
    time.sleep(0.01)
"""


@pytest.fixture
def script():
    folder = tempfile.mkdtemp(dir="/tmp")
    os.chmod(folder, 0o755)
    path = Path(folder) / "service.py"
    path.write_text(SERVICE, encoding="utf-8")
    path.chmod(0o644)
    yield str(path)
    path.unlink()
    os.rmdir(folder)


def _as_target_user():
    os.setgroups([])
    os.setgid(TARGET_USER)
    os.setuid(TARGET_USER)


@asynccontextmanager
async def service(script, *options, sleep=0.0, user=True, env=None):
    child = subprocess.Popen(
        [sys.executable, *options, script, str(sleep)],
        preexec_fn=_as_target_user if user else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        assert read_line(child) == b"ready\n"
        yield child
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
        child.stderr.close()


@asynccontextmanager
async def server():
    async with Client(build_server("observe")) as client:
        yield client


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    text = result.content[0].text
    return text if text.startswith("closed") else json.loads(text)


def directories() -> set[str]:
    return {name for name in os.listdir("/tmp") if name.startswith("pyvoyant-")}


def state(pid: int) -> dict[str, str]:
    rows = Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines()
    return {key: value.strip() for key, _, value in (row.partition(":") for row in rows)}


@pytest.mark.parametrize("user", [True, False], ids=["another user", "root"])
async def test_a_probe_captures_in_a_running_process_and_is_removed(script, user):
    before = directories()
    async with service(script, user=user) as child, server() as client:
        session = await call(client, "attach", pid=child.pid)
        assert session["capabilities"]["probes"] == {"available": True}, session["capabilities"]
        probe = await call(client, "set_probe", file="service.py", content="total = order_id * 2  # PROBED")
        assert probe["state"] == "Armed", probe
        assert probe["functions"] == ["handle"] and probe["file"] == script and probe["line"] == 7
        (made,) = directories() - before
        found = os.stat(f"/tmp/{made}")
        assert (found.st_uid, found.st_mode & 0o777) == (TARGET_USER if user else 0, 0o700)
        page = await call(client, "get_captures", timeoutMs=10_000)
        capture = page["items"][0]
        values = {v["name"]: v["value"] for v in capture["locals"]}
        assert values["secret_token"] == "<redacted>"
        assert values["label"] == repr("order-" + values["order_id"])
        assert [v["name"] for v in capture["locals"] if v.get("argument")] == ["order_id"]
        assert capture["threadName"] == "MainThread" and capture["osThreadId"] == child.pid
        assert [frame["function"] for frame in capture["stack"]] == ["handle", "<module>"]
        assert state(child.pid)["TracerPid"] == "0"
        removed = await call(client, "remove_probe", probeId=probe["probeId"])
        assert (removed["state"], removed["endReason"]) == ("Ended", "Removed")
        assert await call(client, "close_session") == "closed"
        assert directories() == before
        assert child.poll() is None  # the service keeps running


async def test_a_main_thread_in_a_long_call_leaves_the_probe_pending_and_the_loader_cleans_up(script):
    before = directories()
    async with service(script, sleep=4.0) as child, server() as client:
        await call(client, "attach", pid=child.pid)
        pending = await call(client, "set_probe", file="service.py", line=7, timeoutMs=500)
        assert pending["state"] == "Pending"
        assert await call(client, "close_session") == "closed"
        (kept,) = directories() - before
        assert {"loader.py", "agent.py", "closed"} <= set(os.listdir(f"/tmp/{kept}"))
        deadline = time.monotonic() + 15
        while kept in directories():  # the loader runs once the sleep ends, and cleans up
            assert time.monotonic() < deadline, os.listdir(f"/tmp/{kept}")
            time.sleep(0.1)
        child.kill()
        assert child.stderr.read() == b""  # no traceback: the loader's file was still there


@pytest.mark.parametrize(
    ("options", "env", "reason"),
    [
        (["-X", "disable-remote-debug"], None, "(-X disable-remote-debug)"),
        ([], {"PYTHON_DISABLE_REMOTE_DEBUG": "1"}, "(PYTHON_DISABLE_REMOTE_DEBUG is set)"),
    ],
)
async def test_a_target_that_disabled_remote_debugging_has_no_probes(script, options, env, reason):
    async with service(script, *options, env=env) as child, server() as client:
        probes = (await call(client, "attach", pid=child.pid))["capabilities"]["probes"]
        assert probes == {
            "available": False,
            "reason": f"Remote debugging is disabled in the target {reason}.",
        }


# -- targets that block, fork or run many threads, steered through files in their folder --

BLOCKING = """\
import os, sys, time

steer = os.path.dirname(os.path.abspath(__file__))


def handle(order_id):
    total = order_id * 2  # PROBED
    return total


print("ready", flush=True)
number = 0
while not os.path.exists(os.path.join(steer, "block")):
    number += 1
    handle(number)
    time.sleep(0.01)
open(os.path.join(steer, "blocked"), "w").close()
time.sleep(30)  # the main thread is now in one long call
"""

FORKING = """\
import json, os, sys, time

steer = os.path.dirname(os.path.abspath(__file__))


def handle(order_id):
    total = order_id * 2  # PROBED
    return total


print("ready", flush=True)
number = 0
child = None
while True:
    number += 1
    handle(number)
    if child is None and os.path.exists(os.path.join(steer, "fork")):
        child = os.fork()
        if child == 0:
            began = time.monotonic()
            while time.monotonic() - began < 2:
                number += 1
                handle(number)
                time.sleep(0.01)
            tools = [sys.monitoring.get_tool(tool) for tool in range(6)]
            with open(os.path.join(steer, "child.part"), "w") as report:
                json.dump({"tools": tools, "calls": number}, report)
            os.replace(os.path.join(steer, "child.part"), os.path.join(steer, "child.json"))
            os._exit(0)
    if child and child > 0 and os.waitpid(child, os.WNOHANG)[0]:
        child = -1
    time.sleep(0.01)
"""

BUSY = """\
import threading


def handle(order_id):
    total = order_id * 2  # FIRST
    label = str(total)  # SECOND
    return label


def other(order_id):
    doubled = order_id + order_id  # THIRD
    return doubled


def work():
    number = 0
    while True:
        number += 1
        handle(number)
        other(number)


print("ready", flush=True)
for _ in range(3):
    threading.Thread(target=work, daemon=True).start()
work()
"""


@pytest.fixture
def program():
    """Writes a target program into a folder of its own, readable by the target's user;
    the folder also carries the files that steer the program."""
    made = []

    def write(text):
        folder = tempfile.mkdtemp(dir="/tmp")
        os.chmod(folder, 0o777)
        path = Path(folder) / "service.py"
        path.write_text(text, encoding="utf-8")
        path.chmod(0o644)
        made.append(folder)
        return str(path)

    yield write
    for folder in made:
        for name in os.listdir(folder):
            os.unlink(os.path.join(folder, name))
        os.rmdir(folder)


def _steer(script, name):
    Path(script).with_name(name).write_text("", encoding="utf-8")


def _moments(page):
    from datetime import datetime

    return [datetime.fromisoformat(capture["time"]) for capture in page["items"]]


async def test_an_armed_probe_is_removed_while_the_main_thread_is_in_a_long_call(program):
    script = program(BLOCKING)
    before = directories()
    async with service(script) as child, server() as client:
        await call(client, "attach", pid=child.pid)
        probe = await call(client, "set_probe", file="service.py", content="total = order_id * 2  # PROBED")
        assert probe["state"] == "Armed", probe
        assert (await call(client, "get_captures", timeoutMs=10_000))["items"]
        _steer(script, "block")
        blocked = Path(script).with_name("blocked")
        with anyio.fail_after(10):
            while not blocked.exists():  # past the last call of handle: the main thread sleeps
                await anyio.sleep(0.05)
        assert state(child.pid)["State"].startswith("S")
        began = time.monotonic()
        removed = await call(client, "remove_probe", probeId=probe["probeId"])
        assert (removed["state"], removed["endReason"]) == ("Ended", "Removed"), removed
        assert time.monotonic() - began < 2  # the agent's thread did it, not the main thread
        assert await call(client, "close_session") == "closed"
        deadline = time.monotonic() + 5
        while directories() != before:  # the agent's thread also cleans up the directory
            assert time.monotonic() < deadline, directories() - before
            await anyio.sleep(0.1)
        assert child.poll() is None


async def test_a_child_forked_while_a_probe_is_armed_carries_no_probe_and_runs_on(program):
    script = program(FORKING)
    async with service(script) as child, server() as client:
        await call(client, "attach", pid=child.pid)
        probe = await call(
            client,
            "set_probe",
            file="service.py",
            content="total = order_id * 2  # PROBED",
            intervalMs=100,
            maxCaptures=1000,
        )
        assert probe["state"] == "Armed", probe
        _steer(script, "fork")
        report = Path(script).with_name("child.json")
        deadline = time.monotonic() + 10
        while not report.exists():
            assert time.monotonic() < deadline, "the child never reported"
            await anyio.sleep(0.1)
        found = json.loads(report.read_text(encoding="utf-8"))
        assert "pyvoyant" not in found["tools"], found  # the child released the tool id
        page = await call(client, "get_captures", max=1000)
        assert page["items"] and {capture["osThreadId"] for capture in page["items"]} == {child.pid}
        assert (await call(client, "list_probes"))["items"][0]["state"] == "Armed"  # the parent keeps it
        later = await call(client, "get_captures", afterSeq=page["items"][-1]["seq"], timeoutMs=5_000)
        assert later["items"], "the parent still captures after the fork"
        assert await call(client, "close_session") == "closed"
        assert child.poll() is None  # the parent, too, ran on


async def test_several_probes_under_load_keep_their_own_limits(program):
    script = program(BUSY)
    async with service(script) as child, server() as client:
        await call(client, "attach", pid=child.pid)
        first = await call(
            client,
            "set_probe",
            file="service.py",
            content="total = order_id * 2  # FIRST",
            intervalMs=100,
            maxCaptures=5,
        )
        second = await call(
            client,
            "set_probe",
            file="service.py",
            content="label = str(total)  # SECOND",
            intervalMs=500,
            maxCaptures=4,
        )
        third = await call(
            client,
            "set_probe",
            file="service.py",
            content="doubled = order_id + order_id  # THIRD",
            intervalMs=200,
            maxCaptures=50,
        )
        assert {first["state"], second["state"], third["state"]} == {"Armed"}
        # 2 to 4 s on an idle machine, even on one CPU; the limit is a guard against a hang,
        # not a speed claim: a CI runner took over 15 s, with three threads keeping the
        # target's GIL busy.
        started = time.monotonic()
        while True:
            probes = {probe["probeId"]: probe for probe in (await call(client, "list_probes"))["items"]}
            if probes[first["probeId"]]["state"] == probes[second["probeId"]]["state"] == "Ended":
                break
            shown = {key: (p["state"], p.get("captured"), p.get("endReason")) for key, p in probes.items()}
            assert time.monotonic() - started < 60, (round(time.monotonic() - started, 1), shown)
            await anyio.sleep(0.2)
        for asked, limit, gap in ((first, 5, 0.1), (second, 4, 0.5)):
            ended = probes[asked["probeId"]]
            assert (ended["endReason"], ended["captured"]) == ("MaxCaptures", limit), ended
            page = await call(client, "get_captures", probeId=asked["probeId"], max=100)
            moments = _moments(page)
            assert len(moments) == limit, page
            assert all((b - a).total_seconds() >= gap - 0.002 for a, b in itertools.pairwise(moments)), (
                moments
            )
        assert probes[third["probeId"]]["state"] == "Armed"
        removed = await call(client, "remove_probe", probeId=third["probeId"])
        # Removing: the agent's thread did not answer within 2 s (docs/tool-contract.md),
        # which a loaded runner allows; it still ends the probe on its own.
        deadline = time.monotonic() + 30
        while removed["state"] == "Removing" and time.monotonic() < deadline:
            await anyio.sleep(0.2)
            listed = (await call(client, "list_probes"))["items"]
            (removed,) = [probe for probe in listed if probe["probeId"] == third["probeId"]]
        assert (removed["state"], removed.get("endReason")) == ("Ended", "Removed"), removed
        assert await call(client, "close_session") == "closed"
        assert child.poll() is None
