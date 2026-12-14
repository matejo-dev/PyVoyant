"""The observe tools against a real hung process, through the real entry point.

Run inside the containers of docker-compose.yml (see CONTRIBUTING.md): the server is
started as `pyvoyant` and spoken to over stdio, exactly as an MCP client would.
"""

import datetime
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

TARGET_PYTHON = os.environ.get("TARGET_PYTHON", "")
EXPECT_STACKS = os.environ.get("EXPECT_STACKS", "yes") == "yes"
SOURCE = Path(__file__).parent / "target" / "hang.py"


def line_of(marker: str) -> int:
    return next(number for number, row in enumerate(SOURCE.read_text().splitlines(), 1) if marker in row)


DEADLOCK_LINE = line_of("DEADLOCK_LINE")
LEAF_LINE = line_of("LEAF_LINE")
READS_TASKS = EXPECT_STACKS and TARGET_PYTHON == "3.14"

# Without the capability the server may not read the target's user database either.
TARGET_USER = "app" if EXPECT_STACKS else "1000"

readable = pytest.mark.skipif(not EXPECT_STACKS, reason="this server cannot read the target's memory")


@pytest.fixture
async def client():
    command = shutil.which("pyvoyant")
    assert command, "the package's command is not installed"
    async with Client(StdioServerParameters(command=command, args=["--profile", "observe"])) as connected:
        yield connected


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


async def target(client) -> dict:
    """The hung process, once it has reached its deadlock."""
    deadline = time.monotonic() + 30
    while True:
        found = [p for p in await call(client, "list_processes") if p["user"] == TARGET_USER]
        if found or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    assert len(found) == 1, f"expected one process of user {TARGET_USER!r}, saw {found}"
    return found[0]


def process_state(pid: int) -> dict[str, str]:
    rows = Path(f"/proc/{pid}/status").read_text().splitlines()
    return {key: value.strip() for key, value in (row.split(":", 1) for row in rows)}


async def test_the_target_is_found_as_python_without_its_command_line(client):
    process = await target(client)
    # Decided from the mappings, which only a server allowed to inspect the process sees.
    assert process.get("isPython") == (True if EXPECT_STACKS else None)
    assert "commandLine" not in process
    # The server's own interpreter is a Python process too, under another user.
    assert any(p["user"] == "root" for p in await call(client, "list_processes"))


async def test_attach_reports_whether_this_server_can_read_the_target(client):
    session = await call(client, "attach", pid=(await target(client))["pid"])
    assert (session["mode"], session["state"]) == ("Observe", "Running")
    assert session["python"]["user"] == TARGET_USER
    assert session["startedAt"].endswith("Z")
    stacks = session["capabilities"]["stacks"]
    tasks = session["capabilities"]["tasks"]
    if READS_TASKS:
        assert tasks == {"available": True}
    elif EXPECT_STACKS:
        assert tasks["available"] is False and f"this target runs {TARGET_PYTHON}." in tasks["reason"]
    else:
        # Entering another user's filesystem view is refused without CAP_SYS_PTRACE.
        assert tasks["available"] is False and "Permission denied" in tasks["reason"]
    if EXPECT_STACKS:
        assert stacks == {"available": True}
        assert session["python"]["version"].startswith(TARGET_PYTHON + ".")
    else:
        assert stacks["available"] is False
        assert "CAP_SYS_PTRACE" in stacks["reason"]
        assert "version" not in session["python"]
        result = await client.call_tool("get_stacks", {})
        assert result.is_error and "could not be read" in result.content[0].text


@readable
async def test_the_stuck_thread_is_shown_at_the_line_where_it_is_stuck(client):
    process = await target(client)
    await call(client, "attach", pid=process["pid"])
    deadline = time.monotonic() + 30
    while True:  # the target may still be starting
        threads = {t.get("name"): t for t in (await call(client, "get_stacks", locals=True))["items"]}
        top = threads["worker-stuck"]["frames"][0] if threads.get("worker-stuck", {}).get("frames") else {}
        if top.get("function") == "take_twice" or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    assert (top["function"], top["line"]) == ("take_twice", DEADLOCK_LINE)
    assert top["file"].endswith("hang.py")
    # Idle needs the OS thread id, which the reader does not have on CPython 3.9.
    if TARGET_PYTHON == "3.9":
        assert "idle" not in threads["worker-stuck"] and "osThreadId" not in threads["worker-stuck"]
    else:
        assert threads["worker-stuck"]["idle"] is True
        assert threads["MainThread"]["osThreadId"] == process["pid"]
    assert "worker-spin" in threads
    values = {v["name"]: v["value"] for v in top["locals"]}
    assert values["order_id"] == "42"
    assert values["customer"] == '"acme"'
    assert values["api_token"] == "<redacted>"
    assert {v["name"] for v in top["locals"] if v.get("argument")} == {"lock", "order_id", "started"}


@readable
async def test_the_start_time_matches_the_one_the_target_took_itself(client):
    process = await target(client)
    session = await call(client, "attach", pid=process["pid"])
    started_at = datetime.datetime.fromisoformat(session["startedAt"].replace("Z", "+00:00")).timestamp()
    deadline = time.monotonic() + 30
    while True:  # the argument exists once the target has reached its deadlock
        threads = (await call(client, "get_stacks", locals=True))["items"]
        frames = {t.get("name"): t["frames"] for t in threads}
        top = (frames.get("worker-stuck") or [{}])[0]
        own = {v["name"]: v["value"] for v in top.get("locals", [])}.get("started")
        if own is not None or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    assert own is not None, "the target never reached the line that holds its start time"
    # startedAt is whole seconds and is taken by the kernel before the interpreter has
    # loaded; the target's own reading comes after. Both clocks are the host's.
    assert -1 <= int(own) - started_at <= 5, (session["startedAt"], own)


@readable
async def test_reading_does_not_stop_or_trace_the_target(client):
    process = await target(client)
    await call(client, "attach", pid=process["pid"])
    for _ in range(5):
        await call(client, "get_stacks", locals=True)
        state = process_state(process["pid"])
        assert state["TracerPid"] == "0"
        assert not state["State"].startswith(("t", "T")), state["State"]


@readable
async def test_one_thread_can_be_selected_and_the_page_is_bounded(client):
    await call(client, "attach", pid=(await target(client))["pid"])
    only = await call(client, "get_stacks", thread="worker-spin")
    assert [t["name"] for t in only["items"]] == ["worker-spin"]
    first = await call(client, "get_stacks", max=1)
    assert (len(first["items"]), first["total"], first["nextOffset"]) == (1, 4, 1)


@pytest.mark.skipif(not READS_TASKS, reason="asyncio tasks are read on CPython 3.14+ by a server that can")
async def test_the_task_graph_is_read_and_matches_the_loops_thread(client):
    await call(client, "attach", pid=(await target(client))["pid"])
    deadline = time.monotonic() + 30
    while True:  # the loop may still be starting
        found = (await call(client, "list_tasks"))["items"]
        leaves = [t for t in found if t["coroutineStack"] and t["coroutineStack"][-1]["function"] == "leaf"]
        if len(leaves) == 2 or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    (gatherer,) = [t for t in found if t.get("name") == "gatherer"]
    # Only the main thread's event loop is seen (CPython 3.14.10 and 3.14.11;
    # docs/tool-contract.md). If this fails, CPython lifted the limit: update the note.
    assert not [t for t in found if t.get("name") == "side-gatherer"]
    assert len(leaves) == 2
    listed = {t["taskId"]: t for t in found}
    for leaf in leaves:
        assert leaf["coroutineStack"][-1]["line"] == LEAF_LINE
        assert leaf["osThreadId"] == gatherer["osThreadId"]
        (waiter,) = leaf["awaitedBy"]
        if waiter != gatherer["taskId"]:
            # From CPython 3.14.11 the future that gather creates has an entry of its own,
            # between the leaves and the gatherer; up to 3.14.10 the leaves name the gatherer.
            future = listed[waiter]
            assert (future.get("name"), future["coroutineStack"]) == (f"Future-{waiter}", [])
            assert future["awaitedBy"] == [gatherer["taskId"]]
    threads = {t["name"]: t for t in (await call(client, "get_stacks"))["items"]}
    assert gatherer["osThreadId"] == threads["MainThread"]["osThreadId"]


@readable
def test_a_helper_for_a_root_target_in_another_container_holds_its_capabilities_not_the_servers():
    """The server holds CAP_SYS_PTRACE; a root Python process of the other container is the target."""

    def status(pid: str) -> dict[str, str]:
        rows = Path(f"/proc/{pid}/status").read_text().splitlines()
        return {key: value.strip() for key, _, value in (row.partition(":") for row in rows)}

    ptrace = 1 << 19
    assert int(status("self")["CapEff"], 16) & ptrace
    others = [
        pid
        for pid in os.listdir("/proc")
        if pid.isdigit()
        and status(pid)["Name"] == "python"
        and status(pid)["Uid"].split()[1] == "0"
        and not int(status(pid)["CapEff"], 16) & ptrace
    ]
    assert others, "expected the server-nocap container's processes in this PID namespace"
    switch = (
        "import os, sys\n"
        "from pyvoyant.peer import become_peer\n"
        "become_peer(int(sys.argv[1]), int(sys.argv[2]))\n"
        "os.execve('/bin/cat', ['cat', '/proc/self/status'], {})\n"
    )
    start = Path(f"/proc/{others[0]}/stat").read_text().rsplit(")", 1)[1].split()[19]
    shown = subprocess.run(
        [sys.executable, "-I", "-c", switch, others[0], start],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    ).stdout
    helper = {key: value.strip() for key, _, value in (row.partition(":") for row in shown.splitlines())}
    target = status(others[0])
    assert helper["Uid"].split() == ["0"] * 4
    for capability_set in ("CapPrm", "CapEff", "CapBnd"):
        assert helper[capability_set] == target[capability_set], capability_set
    assert not int(helper["CapEff"], 16) & ptrace
    assert helper["NoNewPrivs"] == "1"


async def test_closing_the_session_leaves_the_process_running(client):
    process = await target(client)
    await call(client, "attach", pid=process["pid"])
    result = await client.call_tool("close_session", {})
    assert result.content[0].text == "closed"
    assert await call(client, "list_sessions") == []
    assert process_state(process["pid"])["State"][0] in "RS"
