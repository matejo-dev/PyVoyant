"""The debug profile through the real entry point, in the containers of docker-compose.yml.

The server runs as `pyvoyant --profile debug` over stdio. What only containers show:
the attach rule against a process of another user and of another container, a program
run with the target's CPython (copied into the server's image), and what an attach
does in both server containers, with and without CAP_SYS_PTRACE.
"""

import json
import os
import select
import shutil
import subprocess
import time

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from pyvoyant.peer import CAP_SYS_PTRACE, effective_capabilities, yama_scope

# The target's CPython version, set by docker-compose.yml.
TARGET_PYTHON = os.environ.get("TARGET_PYTHON", "")
VERSION = tuple(int(part) for part in TARGET_PYTHON.split(".")) if TARGET_PYTHON else ()
INTERPRETER = "/opt/target-python/bin/python3"  # the target's CPython (see the Dockerfile)

pytestmark = pytest.mark.skipif(
    not TARGET_PYTHON, reason="runs in docker-compose.yml's server, which sets TARGET_PYTHON"
)

PROGRAM = """\
def add(a, b):
    total = a + b  # BREAK_LINE
    return total


print("sum", add(1, 2))
"""


@pytest.fixture
async def client():
    command = shutil.which("pyvoyant")
    assert command, "the package's command is not installed"
    async with Client(StdioServerParameters(command=command, args=["--profile", "debug"])) as connected:
        yield connected


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content[0].text
    text = result.content[0].text
    try:
        return json.loads(text)
    except ValueError:
        return text


async def error(client, tool, **arguments) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error, result.content[0].text
    return result.content[0].text


def _mount_namespace(pid) -> str:
    return os.readlink(f"/proc/{pid}/ns/mnt")


@pytest.fixture
def sleeper():
    """A program of the server's own user, in its container, run with the target's CPython."""
    code = "import time\nprint('ready', flush=True)\nwhile True:\n    time.sleep(0.05)\n"
    process = subprocess.Popen([INTERPRETER, "-c", code], stdout=subprocess.PIPE)
    readable, _, _ = select.select([process.stdout], [], [], 30)
    assert readable and process.stdout.readline() == b"ready\n"  # its main thread runs Python
    yield process
    process.kill()
    process.wait()
    process.stdout.close()


async def test_a_program_runs_under_the_debugger_with_the_targets_python(client, tmp_path):
    program = tmp_path / "add.py"
    program.write_text(PROGRAM, encoding="utf-8")
    if VERSION < (3, 10):
        refused = await error(client, "debug_launch", program=str(program), python=INTERPRETER)
        assert "is not a Python interpreter debugpy can run (CPython 3.10 or later)" in refused
        assert f"answered '{TARGET_PYTHON}'" in refused
        return
    info = await call(client, "debug_launch", program=str(program), python=INTERPRETER, stopAtEntry=True)
    assert (info["mode"], info["state"], info["stop"]["reason"]) == ("Debug", "Stopped", "Entry")
    await call(client, "set_breakpoint", file="add.py", content="total = a + b  # BREAK_LINE")
    stop = await call(client, "continue")
    assert stop["stop"]["line"] == 2
    assert (await call(client, "evaluate", expression="a + b"))["result"] == "3"
    end = await call(client, "continue")
    assert (end["state"], end.get("exitCode")) == ("Exited", 0)
    assert "sum 3" in (await call(client, "get_output"))["text"]


async def test_a_process_of_another_user_is_refused_and_said_so_beforehand(client):
    found = [p for p in await call(client, "list_processes") if p["user"] in ("app", "1000")]
    assert len(found) == 1, found
    observed = await call(client, "attach", pid=found[0]["pid"])
    reason = observed["capabilities"]["debugger"]["reason"]
    assert f"process {found[0]['pid']} runs as user 1000 and this server as user 0" in reason
    assert (await error(client, "debug_attach", pid=found[0]["pid"])).endswith(reason)


async def test_a_process_of_another_container_is_refused(client):
    own = _mount_namespace("self")
    others = [
        p
        for p in await call(client, "list_processes")
        if p["user"] in ("root", "0") and p.get("isPython") and _mount_namespace(p["pid"]) != own
    ]
    if not others:
        pytest.skip("no Python process of this server's user runs in another container now")
    refused = await error(client, "debug_attach", pid=others[0]["pid"])
    assert "is in another mount namespace than this server (another container?)" in refused


def _yama_without_ptrace() -> bool:
    """Whether the kernel's Yama module refuses this server any attach: ptrace_scope 1 or
    more (CI's hosted runners) and no CAP_SYS_PTRACE (the server-nocap service)."""
    return yama_scope() >= 1 and not effective_capabilities() >> CAP_SYS_PTRACE & 1


async def test_attach_to_a_process_of_this_container_and_user(client, sleeper):
    if _yama_without_ptrace():
        refused = await error(client, "debug_attach", pid=sleeper.pid)
        assert "lets only a holder of CAP_SYS_PTRACE attach" in refused
        return
    if VERSION < (3, 10):
        assert "debugpy runs on 3.10 or later" in await error(client, "debug_attach", pid=sleeper.pid)
        return
    if VERSION < (3, 14):
        refused = await error(client, "debug_attach", pid=sleeper.pid)
        assert "Before 3.14 debugpy injects its debugger with gdb or lldb" in refused
        return
    # Without Yama, a process of the server's own user needs no CAP_SYS_PTRACE (measured).
    info = await call(client, "debug_attach", pid=sleeper.pid)
    assert (info["mode"], info["state"]) == ("Debug", "Running")
    assert await call(client, "pause") == "pausing"
    assert (await call(client, "wait_for_any_stop", timeoutMs=15000))["stop"]["reason"] == "Pause"
    assert (await call(client, "evaluate", expression="6 * 7"))["result"] == "42"
    await call(client, "continue", timeoutMs=200)
    assert await call(client, "close_session") == "closed"
    time.sleep(0.5)
    assert sleeper.poll() is None, "detaching left the process running"
