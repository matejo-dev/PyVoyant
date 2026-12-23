"""The debug profile as an MCP client sees it, driving real debugpy and real target programs.

Every test starts its own server, launches or attaches to processes of its own, and
leaves the server's shutdown to end what it launched. Line numbers come from marker
comments in targets/app.py, so the program can change without breaking the tests.
"""

import asyncio
import contextlib
import itertools
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import debugpy
import pytest
from mcp import Client, MCPError
from mcp.client.stdio import StdioServerParameters

from pyvoyant import instructions
from pyvoyant.debug import engine
from pyvoyant.debug import tools as debug_tools
from pyvoyant.debug.engine import injection_tool_missing
from pyvoyant.server import build_server
from pyvoyant.sessions import SessionManager

from .conftest import read_line
from .test_server import OBSERVE_TOOLS

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="the debug profile runs on Linux"),
    pytest.mark.usefixtures("without_coverage"),
]

APP = Path(__file__).parent / "targets" / "app.py"
SOURCE = APP.read_text(encoding="utf-8").splitlines()
STARTS_CHILDREN = APP.with_name("parent.py")

DEBUG_TOOLS = {
    "debug_launch",
    "debug_attach",
    "debug_test",
    "restart_debugging",
    "set_auto_attach",
    "get_output",
    "set_breakpoint",
    "set_function_breakpoint",
    "set_exception_breakpoints",
    "list_breakpoints",
    "remove_breakpoint",
    "clear_all_breakpoints",
    "continue",
    "step_over",
    "step_into",
    "step_out",
    "pause",
    "wait_for_any_stop",
    "get_threads",
    "get_callstack",
    "get_scopes",
    "get_variables",
    "evaluate",
    "get_exception_info",
}
# The hints of docs/tool-contract.md: RO read-only, D destructive, I idempotent.
READ_ONLY = {
    "get_output",
    "list_breakpoints",
    "get_threads",
    "get_callstack",
    "get_scopes",
}
DESTRUCTIVE = {"restart_debugging", "evaluate"}
IDEMPOTENT = {
    "set_auto_attach",
    "set_exception_breakpoints",
    "remove_breakpoint",
    "clear_all_breakpoints",
    "pause",
}

needs_314 = pytest.mark.skipif(
    sys.version_info < (3, 14), reason="before CPython 3.14 debugpy attaches with gdb"
)


def marker(name: str) -> int:
    return next(number for number, row in enumerate(SOURCE, 1) if row.endswith(f"# {name}"))


def content(name: str) -> str:
    return SOURCE[marker(name) - 1].strip()


@asynccontextmanager
async def debug_client(**options):
    async with Client(build_server("debug", **options)) as client:
        yield client


async def call(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    text = result.content[0].text
    assert not result.is_error, f"{tool}: {text}"
    try:
        return json.loads(text)
    except ValueError:
        return text  # a plain string result


async def error(client, tool, **arguments) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error, f"{tool} did not fail: {result.content[0].text}"
    return result.content[0].text


async def launch(client, *args, **options):
    options.setdefault("python", sys.executable)
    options.setdefault("program", str(APP))
    return await call(client, "debug_launch", args=list(args), **options)


async def status_until(client, check, session_id=None, seconds=30.0):
    deadline = time.monotonic() + seconds
    while True:
        arguments = {"sessionId": session_id} if session_id else {}
        status = await call(client, "session_status", **arguments)
        if check(status) or time.monotonic() > deadline:
            return status
        await anyio.sleep(0.2)


def _parent(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    return int(stat[stat.rfind(")") + 2 :].split()[1])


def adapters() -> list[int]:
    """debugpy adapters started by this process (the server runs in it)."""
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit() and _parent(int(name)) == os.getpid():
            try:
                command = Path(f"/proc/{name}/cmdline").read_bytes()
            except OSError:
                continue
            if b"debugpy.adapter" in command:
                found.append(int(name))
    return found


def listening(pid: int) -> list[str]:
    """The TCP sockets a process listens on, as /proc/net shows them."""
    inodes = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        with contextlib.suppress(OSError):
            link = os.readlink(f"/proc/{pid}/fd/{fd}")
            if link.startswith("socket:["):
                inodes.add(link[len("socket:[") : -1])
    found = []
    for table in ("tcp", "tcp6"):
        for row in Path(f"/proc/{pid}/net/{table}").read_text(encoding="utf-8").splitlines()[1:]:
            fields = row.split()
            if fields[3] == "0A" and fields[9] in inodes:  # 0A: LISTEN
                found.append(fields[1])
    return found


async def ended(pid: int, seconds: float = 15.0) -> bool:
    """The process is gone, or a zombie nobody reaps yet."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except OSError:
            return True
        if stat[stat.rfind(")") + 2 :].split()[0] in ("Z", "X"):
            return True
        await anyio.sleep(0.1)
    return False


def start(*args: str, executable: str = sys.executable, **options) -> subprocess.Popen:
    process = subprocess.Popen([executable, *args], **options)
    # attach decides "is Python" from the mappings: wait until the interpreter is mapped.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError):
            if "python" in Path(f"/proc/{process.pid}/maps").read_text(encoding="utf-8"):
                break
        time.sleep(0.02)
    return process


def stop_process(process: subprocess.Popen) -> None:
    process.kill()
    process.wait()


# -- the surface -----------------------------------------------------------------------------


async def test_the_debug_profile_adds_its_tools_to_the_observe_ones_with_the_contract_hints():
    async with debug_client() as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == OBSERVE_TOOLS | DEBUG_TOOLS
        for name in DEBUG_TOOLS:
            hints = tools[name].annotations
            assert tools[name].description and hints.open_world_hint is False
            assert hints.read_only_hint is (name in READ_ONLY), name
            assert hints.destructive_hint is (name in DESTRUCTIVE), name
            assert hints.idempotent_hint is (name in READ_ONLY | IDEMPOTENT), name
        assert "terminate=false is refused for a launched one" in tools["close_session"].description
        assert client.instructions == instructions.DEBUG
        assert await call(client, "get_instructions") == instructions.DEBUG


def test_the_observe_profile_never_loads_the_debugger():
    code = (
        "import sys\n"
        "from pyvoyant.server import build_server\n"
        "build_server('observe')\n"
        "loaded = [m for m in sys.modules if m.startswith(('pyvoyant.debug', 'debugpy'))]\n"
        "assert not loaded, loaded\n"
        "build_server('debug')\n"
        "assert 'pyvoyant.debug.tools' in sys.modules\n"
        "assert 'debugpy' not in sys.modules, 'the server itself never imports debugpy'\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


def test_without_debugpy_the_debug_profile_does_not_start(monkeypatch):
    monkeypatch.setitem(sys.modules, "debugpy", None)  # as if it were not installed
    with pytest.raises(ValueError, match=r"needs debugpy.*pyvoyant\[debug\]"):
        build_server("debug")


# -- a launched program ------------------------------------------------------------------------


async def test_a_launched_program_is_inspected_stepped_run_to_its_end_and_restarted():
    async with debug_client() as client:
        info = await launch(client, stopAtEntry=True, env={"APP_FLAG": "on"})
        assert info["mode"] == "Debug"
        assert info["state"] == "Stopped"
        assert info["stop"]["reason"] == "Entry"
        assert info["capabilities"]["debugger"] == {"available": True}
        # Without auto-attach only the adapter's listener for its own debuggee is open, and
        # that one checks a secret token; the one for clients (no token) is not opened.
        [adapter] = adapters()
        assert len(listening(adapter)) == 1

        # A relative file is taken from the program's working directory: its folder.
        added = await call(client, "set_breakpoint", file="app.py", content=content("PRICE_LINE"))
        assert added == {"id": 1, "verified": True, "file": str(APP), "line": marker("PRICE_LINE")}
        assert await call(client, "list_breakpoints") == [added]

        hit = await call(client, "continue")
        assert hit["state"] == "Stopped"
        assert hit["stop"]["reason"] == "Breakpoint"
        assert (hit["stop"]["file"], hit["stop"]["line"]) == (str(APP), marker("PRICE_LINE"))
        threads = await call(client, "get_threads")
        assert hit["stop"]["threadId"] in {thread["id"] for thread in threads}
        frames = await call(client, "get_callstack")
        assert [frame["function"] for frame in frames[:2]] == ["price", "main"]
        assert frames[0]["line"] == marker("PRICE_LINE")
        assert len(await call(client, "get_callstack", startFrame=1, levels=1)) == 1

        scopes = await call(client, "get_scopes", frameId=frames[0]["id"])
        local = await call(client, "get_variables", variablesReference=scopes[0]["variablesReference"])
        assert "total" not in local
        shown = {variable["name"]: variable for variable in local["items"]}
        assert shown["order"]["value"] == "Order(0)"
        assert shown["order"]["type"] == "Order"
        assert shown["items"]["value"] == "[1, 2, 0]"
        # Showing the order ran the target's own __repr__.
        assert (await call(client, "evaluate", expression="len(REPR_CALLS) > 0"))["result"] == "True"
        attributes = await call(
            client, "get_variables", variablesReference=shown["order"]["variablesReference"]
        )
        assert any(item["name"] == "number" and item["value"] == "0" for item in attributes["items"])
        # Expanding it ran its property getter too.
        assert any(item["name"] == "label" and item["value"] == "'order 0'" for item in attributes["items"])
        assert (await call(client, "evaluate", expression="0 in GETTER_CALLS"))["result"] == "True"

        # A collection is paged by the server, over at most the first 100 items debugpy gives.
        outer = await call(client, "get_scopes", frameId=frames[1]["id"])
        main_locals = await call(client, "get_variables", variablesReference=outer[0]["variablesReference"])
        many = next(item for item in main_locals["items"] if item["name"] == "many")
        first = await call(client, "get_variables", variablesReference=many["variablesReference"], max=30)
        assert first["truncated"] is True
        assert first["nextOffset"] == 30
        assert "total" not in first
        rest = await call(
            client, "get_variables", variablesReference=many["variablesReference"], offset=30, max=1000
        )
        indexes = [int(item["name"]) for item in first["items"] + rest["items"] if item["name"].isdigit()]
        assert indexes == list(range(100))
        assert (await call(client, "evaluate", expression="many[500]", frameId=frames[1]["id"]))[
            "result"
        ] == "500"

        flag = await call(client, "evaluate", expression="__import__('os').environ['APP_FLAG']")
        assert flag["result"] == "'on'"
        failed = await call(client, "evaluate", expression="undefined_name + 1")
        assert set(failed) == {"error"}
        assert "undefined_name" in failed["error"]
        assert await call(client, "get_exception_info") is None

        stepped = await call(client, "step_over")
        assert stepped["stop"]["reason"] == "Step"
        assert stepped["stop"]["line"] == marker("RETURN_LINE")
        assert "not valid now" in await error(client, "get_scopes", frameId=frames[0]["id"])
        assert "not valid now" in await error(
            client, "get_variables", variablesReference=scopes[0]["variablesReference"]
        )
        assert "not valid now" in await error(client, "evaluate", expression="1", frameId=frames[0]["id"])
        returned = await call(client, "step_out")
        assert returned["stop"]["line"] == marker("CALL_LINE")
        assert (await call(client, "step_into", threadId=hit["stop"]["threadId"]))["state"] == "Stopped"

        # What the server checks before asking the debugger.
        assert "timeoutMs must be between" in await error(client, "continue", timeoutMs=-1)
        assert "levels between 1 and 1000" in await error(client, "get_callstack", levels=0)
        assert "expression is empty" in await error(client, "evaluate", expression="  ")
        assert "is not running" in await error(client, "pause")
        unknown = await error(client, "step_over", threadId=123456789)
        assert "not one of the debugger's threads" in unknown
        assert "osThreadId" in unknown
        assert "maxChars must be between" in await error(client, "get_output", maxChars=0)
        assert "There is no file" in await error(client, "set_breakpoint", file="missing.py", line=1)

        assert await call(client, "clear_all_breakpoints") == "cleared 1 breakpoint(s)"
        end = await call(client, "continue")
        assert end["state"] == "Exited"
        assert end.get("exitCode") == 0
        output = await call(client, "get_output")
        assert "app started" in output["text"]
        assert "to stderr" in output["text"]
        assert "total 25" in output["text"]
        assert (output["truncated"], output["state"], output["exitCode"]) == (False, "Exited", 0)
        tail = await call(client, "get_output", maxChars=5)
        assert tail["truncated"] is True
        assert len(tail["text"]) == 5
        gone = await error(client, "get_callstack")
        assert "has exited with exit code 0" in gone
        assert "restart_debugging" in gone

        # Kept while the process is gone, sent to the debugger when it runs again.
        kept = await call(client, "set_breakpoint", file="app.py", content=content("RETURN_LINE"))
        assert (kept["id"], kept["verified"]) == (2, False)
        dropped = await call(client, "set_breakpoint", file="app.py", content=content("PRICE_LINE"))
        assert await call(client, "remove_breakpoint", id=dropped["id"]) is True
        await call(client, "set_function_breakpoint", functionName="no_such_function")
        await call(client, "set_exception_breakpoints", filters=["uncaught", "uncaught"])
        again = await call(client, "restart_debugging")
        assert again["sessionId"] == info["sessionId"]
        assert again["pid"] != info["pid"]
        assert again["stop"]["reason"] == "Entry"
        assert (await call(client, "get_output"))["text"] == ""
        assert await call(client, "list_breakpoints") == [
            {"id": 2, "verified": True, "file": str(APP), "line": marker("RETURN_LINE")},
            {"id": 4, "functionName": "no_such_function"},
        ]
        assert (await call(client, "continue"))["stop"]["line"] == marker("RETURN_LINE")

        refused = await error(client, "close_session", terminate=False)
        assert "terminate=false cannot be honoured" in refused
        assert await call(client, "close_session") == "closed"
        assert await ended(again["pid"])
        assert await ended(info["pid"])
        assert await call(client, "list_sessions") == []


async def test_conditions_hit_counts_log_messages_and_function_breakpoints():
    async with debug_client() as client:
        await launch(client, stopAtEntry=True)
        assert "bare name" in await error(client, "set_function_breakpoint", functionName="app.price")
        function = await call(client, "set_function_breakpoint", functionName="price")
        assert function == {"id": 1, "functionName": "price"}
        nowhere = await call(client, "set_function_breakpoint", functionName="no_such_function")
        assert nowhere == {"id": 2, "functionName": "no_such_function"}  # accepted: never stops
        assert await call(client, "list_breakpoints") == [function, nowhere]
        stop = await call(client, "continue")
        assert stop["stop"]["reason"] == "FunctionBreakpoint"
        assert (await call(client, "get_callstack", levels=1))[0]["function"] == "price"
        assert await call(client, "remove_breakpoint", id=1) is True
        assert await call(client, "remove_breakpoint", id=1) is False

        await call(client, "set_breakpoint", file="app.py", content=content("RETURN_LINE"), hitCondition="2")
        assert (await call(client, "continue"))["stop"]["line"] == marker("RETURN_LINE")
        assert (await call(client, "evaluate", expression="order.number"))["result"] == "1"
        assert await call(client, "clear_all_breakpoints") == "cleared 2 breakpoint(s)"

        await call(
            client,
            "set_breakpoint",
            file="app.py",
            content=content("PRICE_LINE"),
            condition="order.number == 3",
        )
        assert (await call(client, "continue"))["stop"]["line"] == marker("PRICE_LINE")
        assert (await call(client, "evaluate", expression="order.number"))["result"] == "3"
        await call(client, "clear_all_breakpoints")

        await call(
            client,
            "set_breakpoint",
            file="app.py",
            content=content("PRICE_LINE"),
            logMessage="price of {order.number}",
        )
        await call(
            client,
            "set_breakpoint",
            file="app.py",
            content=content("CALL_LINE"),
            condition="this is not python",
        )
        listed = await call(client, "list_breakpoints")
        assert [item.get("logMessage") or item.get("condition") for item in listed] == [
            "price of {order.number}",
            "this is not python",
        ]
        # A log message does not stop; a condition that cannot run never stops either.
        end = await call(client, "continue")
        assert end["state"] == "Exited"
        assert "price of 4" in (await call(client, "get_output"))["text"]


async def test_exception_breakpoints_stop_where_their_filter_says():
    async with debug_client() as client:
        await launch(client, "raise", stopAtEntry=True)
        assert "filters" in await error(client, "set_exception_breakpoints", filters=["all"])
        # With every frame in scope, "raised" also stops each time a library raises and
        # catches (measured: over a hundred times in the re module before the program's
        # own), so it is switched on just before the program raises.
        await call(client, "set_breakpoint", file="app.py", content=content("RAISE_LINE"))
        assert (await call(client, "continue"))["stop"]["line"] == marker("RAISE_LINE")
        await call(client, "clear_all_breakpoints")
        assert await call(client, "set_exception_breakpoints", filters=["raised"]) == "ok"
        stop = await call(client, "continue")
        assert stop["stop"]["line"] == marker("CAUGHT_LINE")
        assert stop["stop"]["reason"] == "Exception"
        before = await call(client, "evaluate", expression="len(STR_CALLS)")
        caught = await call(client, "get_exception_info")
        assert caught["typeName"] == "Declined"
        assert "caught on purpose" in caught["description"]
        # Describing it ran the exception's own __str__, at this call and not only at the stop.
        after = await call(client, "evaluate", expression="len(STR_CALLS)")
        assert int(after["result"]) > int(before["result"])

        await call(client, "set_exception_breakpoints", filters=["uncaught"])
        stop = await call(client, "continue")
        assert stop["stop"]["line"] == marker("UNCAUGHT_LINE")
        escaped = await call(client, "get_exception_info", threadId=stop["stop"]["threadId"])
        assert escaped["typeName"] == "KeyError"
        assert "uncaught on purpose" in escaped["description"]

        assert await call(client, "set_exception_breakpoints", filters=[]) == "ok"
        end = await call(client, "continue")
        assert end["state"] == "Exited"
        assert end.get("exitCode") == 1


async def test_running_programs_are_paused_and_the_default_session_is_the_last_stopped():
    async with debug_client() as client:
        first = await launch(client, "forever")
        second = await launch(client, "forever")
        assert (first["state"], second["state"]) == ("Running", "Running")
        assert await call(client, "wait_for_any_stop", timeoutMs=100) == {"timedOut": True}
        assert "none has stopped yet" in await error(client, "session_status")
        assert "is running" in await error(client, "get_threads", sessionId=first["sessionId"])

        assert await call(client, "pause", sessionId=first["sessionId"]) == "pausing"
        event = await call(client, "wait_for_any_stop", timeoutMs=15000)
        assert event["sessionId"] == first["sessionId"]
        assert event["state"] == "Stopped"
        assert event["stop"]["reason"] == "Pause"
        assert await call(client, "wait_for_any_stop", timeoutMs=100) == {"timedOut": True}  # consumed
        assert (await call(client, "session_status"))["sessionId"] == first["sessionId"]

        names = {thread["name"] for thread in await call(client, "get_threads")}
        assert {"MainThread", "ticker"} <= names
        ticks = (await call(client, "evaluate", expression="TICKS[0]"))["result"]
        await anyio.sleep(0.5)
        assert (await call(client, "evaluate", expression="TICKS[0]"))["result"] == ticks  # all stopped
        stacks = await call(client, "get_stacks")
        assert len(stacks["items"]) >= 2  # the observe tools read a stopped target too

        late = await call(client, "continue", timeoutMs=300)
        assert late["state"] == "Running"
        assert "wait_for_any_stop" in late["message"]
        await call(client, "pause", sessionId=first["sessionId"])
        assert (await call(client, "wait_for_any_stop", timeoutMs=15000))["sessionId"] == first["sessionId"]
        later = (await call(client, "evaluate", expression="TICKS[0]"))["result"]
        assert int(later) > int(ticks)  # the other thread ran while the session was continued

        await call(client, "pause", sessionId=second["sessionId"])
        assert (await call(client, "wait_for_any_stop", timeoutMs=15000))["sessionId"] == second["sessionId"]
        assert (await call(client, "session_status"))["sessionId"] == second["sessionId"]
    for pid in (first["pid"], second["pid"]):
        assert await ended(pid), "the server's shutdown ends what it launched"


async def test_a_program_left_running_reports_its_end_to_wait_for_any_stop():
    async with debug_client() as client:
        info = await call(client, "debug_launch", program=str(APP), args=["exit"])  # python3 from PATH
        event = await call(client, "wait_for_any_stop", timeoutMs=30000)
        assert event == {"sessionId": info["sessionId"], "state": "Exited", "exitCode": 3}
        status = await call(client, "session_status")
        assert (status["mode"], status["state"], status["exitCode"]) == ("Debug", "Exited", 3)
        assert "total 25" in (await call(client, "get_output"))["text"]
        # Run again the same way: not held at its entry either.
        again = await call(client, "restart_debugging")
        assert again["state"] in ("Running", "Exited")  # a short program may be done already
        event = await call(client, "wait_for_any_stop", timeoutMs=30000)
        assert (event["state"], event["exitCode"]) == ("Exited", 3)


async def test_a_launch_that_cannot_start_leaves_no_session_and_says_why(tmp_path):
    async with debug_client() as client:
        assert "exactly one of program" in await error(client, "debug_launch")
        assert "exactly one of program" in await error(client, "debug_launch", program=str(APP), module="app")
        assert "module is empty" in await error(client, "debug_launch", module=" ")
        assert "There is no file" in await error(client, "debug_launch", program="nowhere.py")
        assert "is not a directory" in await error(
            client, "debug_launch", module="app", cwd=str(tmp_path / "no")
        )
        assert "was not found" in await error(client, "debug_launch", module="app", python="no-such-python")
        assert "was not found" in await error(
            client, "debug_launch", module="app", python="bin/python", cwd=str(tmp_path)
        )
        assert "invalid variable name" in await error(
            client, "debug_launch", program=str(APP), env={"A=B": "1"}, python=sys.executable
        )
        # Not a Python: refused at once (debugpy itself would wait a minute for it).
        not_python = await error(client, "debug_launch", module="app", python="/bin/true")
        assert "is not a Python interpreter debugpy can run (CPython 3.10 or later)" in not_python
        assert "answered 'nothing'" in not_python
        script = tmp_path / "not-a-program"
        script.write_bytes(b"\x00\x01")
        script.chmod(0o755)
        assert "cannot be run" in await error(client, "debug_launch", module="app", python=str(script))
        failed = await error(client, "debug_launch", module="no_such_module_here", python=sys.executable)
        assert "ended before it started running with exit code 1" in failed
        assert "No module named" in failed
        assert await call(client, "list_sessions") == []
        assert "There is no session yet" in await error(client, "continue")


async def test_a_restart_is_seen_as_starting_and_one_that_fails_leaves_the_session_exited(tmp_path):
    program = tmp_path / "app.py"
    program.write_bytes(APP.read_bytes())
    async with debug_client() as client:
        info = await launch(client, stopAtEntry=True, program=str(program))
        restart = asyncio.create_task(client.call_tool("restart_debugging", {}))
        status = await status_until(client, lambda status: status["state"] == "Starting", seconds=15)
        assert status["state"] == "Starting"
        assert "still starting" in await error(client, "get_threads")
        assert not (await restart).is_error
        program.unlink()
        failed = await error(client, "restart_debugging")
        assert "The relaunch failed and the session is left Exited" in failed
        assert "No such file or directory" in failed
        status = await call(client, "session_status")
        assert (status["sessionId"], status["state"]) == (info["sessionId"], "Exited")


async def test_a_test_runs_under_the_debugger_and_one_without_pytest_fails_at_once(tmp_path):
    (tmp_path / "calc.py").write_text(
        "def add(a, b):\n    result = a + b\n    return result\n", encoding="utf-8"
    )
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n", encoding="utf-8"
    )
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "bare")], check=True)
    async with debug_client() as client:
        assert "target is empty" in await error(client, "debug_test", target=" ")
        info = await call(
            client, "debug_test", target="test_calc.py::test_add", cwd=str(tmp_path), python=sys.executable
        )
        assert info["state"] == "Stopped"
        assert info["stop"]["reason"] == "Entry"
        await call(client, "set_breakpoint", file="calc.py", content="result = a + b")
        stop = await call(client, "continue")
        assert stop["stop"]["file"] == str(tmp_path / "calc.py")
        frames = await call(client, "get_callstack")
        assert [frame["function"] for frame in frames[:2]] == ["add", "test_add"]
        end = await call(client, "continue")
        assert end["state"] == "Exited"
        assert end.get("exitCode") == 0
        assert "1 passed" in (await call(client, "get_output"))["text"]
        await call(client, "close_session")

        # An interpreter relative to cwd; this one has no pytest.
        failed = await error(
            client, "debug_test", target="test_calc.py", cwd=str(tmp_path), python="bare/bin/python"
        )
        assert "ended before it started running" in failed
        assert "No module named pytest" in failed


async def test_child_processes_become_sessions_of_their_own_when_asked():
    async with debug_client(allow_auto_attach=True) as client:
        assert await call(client, "set_auto_attach", enabled=True) == "on"
        parent = await launch(client, "children", stopAtEntry=True)
        [adapter] = adapters()
        assert len(listening(adapter)) == 2  # now also the one child processes connect to
        await call(client, "set_breakpoint", file="app.py", content=content("PRICE_LINE"))
        # The parent waits for its child, which stops first.
        assert (await call(client, "continue", timeoutMs=1000))["state"] == "Running"
        event = await call(client, "wait_for_any_stop", timeoutMs=30000)
        child = event["sessionId"]
        assert child != parent["sessionId"]
        assert event["stop"]["line"] == marker("PRICE_LINE")
        assert [item["line"] for item in await call(client, "list_breakpoints", sessionId=child)] == [
            marker("PRICE_LINE")
        ]
        status = await call(client, "session_status", sessionId=child)
        assert status["mode"] == "Debug"
        assert status["pid"] != parent["pid"]
        await call(client, "clear_all_breakpoints", sessionId=child)
        assert (await call(client, "continue", sessionId=child))["state"] == "Exited"
        event = await call(client, "wait_for_any_stop", timeoutMs=30000)
        assert event["sessionId"] == parent["sessionId"]
        assert event["stop"]["line"] == marker("PRICE_LINE")
        assert await call(client, "set_auto_attach", enabled=False) == "off"


async def test_a_child_that_stops_before_its_session_is_open_is_still_reported(monkeypatch):
    opened = SessionManager.open
    calls = []

    async def slow(self, pid):
        calls.append(pid)
        if len(calls) > 1:  # the child's: it reaches its breakpoint before it has a session
            await anyio.sleep(3)
        return await opened(self, pid)

    monkeypatch.setattr(SessionManager, "open", slow)
    async with debug_client(allow_auto_attach=True) as client:
        assert await call(client, "set_auto_attach", enabled=True) == "on"
        parent = await launch(client, "children", stopAtEntry=True)
        await call(client, "set_breakpoint", file="app.py", content=content("PRICE_LINE"))
        assert (await call(client, "continue", timeoutMs=1000))["state"] == "Running"
        event = await call(client, "wait_for_any_stop", timeoutMs=30000)
        assert "timedOut" not in event, "the stop came before the session, and was lost"
        assert event["sessionId"] != parent["sessionId"]
        assert event["stop"]["line"] == marker("PRICE_LINE")
        await call(client, "clear_all_breakpoints", sessionId=event["sessionId"])


@needs_314
async def test_list_tasks_reads_a_stopped_asyncio_program():
    async with debug_client() as client:
        await launch(client, "asyncio", stopAtEntry=True)
        await call(client, "set_breakpoint", file="app.py", content=content("LEAF_LINE"))
        assert (await call(client, "continue"))["stop"]["line"] == marker("LEAF_LINE")
        tasks = await call(client, "list_tasks")
        functions = {frame["function"] for task in tasks["items"] for frame in task["coroutineStack"]}
        assert "leaf" in functions


# -- a running process -------------------------------------------------------------------------


async def test_attach_is_refused_where_it_cannot_work_and_terminate_ends_an_observed_process():
    async with debug_client() as client:
        assert "There is no process" in await error(client, "debug_attach", pid=99999999)
        assert "timeoutMs must be between" in await error(
            client, "debug_attach", pid=os.getpid(), timeoutMs=-1
        )
        sleeper = subprocess.Popen(["sleep", "60"])
        try:
            assert "does not run a python executable" in await error(client, "debug_attach", pid=sleeper.pid)
        finally:
            stop_process(sleeper)
        if os.geteuid() == 0:
            other = start("-c", "import time; time.sleep(60)", user=1000, group=1000)
            try:
                refused = await error(client, "debug_attach", pid=other.pid)
                assert "runs as user 1000 and this server as user 0" in refused
                observed = await call(client, "attach", pid=other.pid)
                assert observed["capabilities"]["debugger"]["available"] is False
                assert refused.endswith(observed["capabilities"]["debugger"]["reason"])  # told beforehand
                await call(client, "close_session")
            finally:
                stop_process(other)
        victim = start("-c", "import time; time.sleep(60)")
        try:
            observed = await call(client, "attach", pid=victim.pid)
            assert observed["mode"] == "Observe"
            assert "observed only" in await error(client, "get_threads")
            assert await call(client, "close_session", terminate=True) == "closed"
            assert victim.wait(timeout=10) == -signal.SIGKILL
        finally:
            stop_process(victim)


@pytest.mark.skipif(
    not injection_tool_missing() or sys.version_info >= (3, 14),
    reason="needs CPython < 3.14 without gdb",
)
async def test_before_314_without_an_injector_attach_is_refused_before_it_is_tried():
    target = start(str(APP), "forever")
    try:
        async with debug_client() as client:
            observed = await call(client, "attach", pid=target.pid)
            reason = observed["capabilities"]["debugger"]["reason"]
            assert "injects its debugger with gdb" in reason
            assert (await error(client, "debug_attach", pid=target.pid)).endswith(reason)
            assert (await call(client, "session_status"))["mode"] == "Observe"
        assert target.poll() is None
    finally:
        stop_process(target)


@needs_314
async def test_the_debugger_attaches_to_a_running_program_and_detaching_leaves_it_running():
    target = start(str(APP), "forever")
    try:
        async with debug_client() as client:
            observed = await call(client, "attach", pid=target.pid)
            assert observed["capabilities"]["debugger"] == {"available": True}
            info = await call(client, "debug_attach", pid=target.pid)
            assert info["sessionId"] == observed["sessionId"]
            assert (info["mode"], info["state"]) == ("Debug", "Running")
            assert (await call(client, "debug_attach", pid=target.pid))["sessionId"] == info["sessionId"]
            await call(client, "set_breakpoint", file=str(APP), content=content("FOREVER_LINE"))
            event = await call(client, "wait_for_any_stop", timeoutMs=15000)
            assert event["stop"]["line"] == marker("FOREVER_LINE")
            assert (await call(client, "evaluate", expression="mode"))["result"] == "'forever'"
            assert "was not launched by this server" in await error(client, "restart_debugging")
            await call(client, "clear_all_breakpoints")
            assert (await call(client, "continue", timeoutMs=300))["state"] == "Running"
            assert await call(client, "close_session") == "closed"
            await anyio.sleep(0.5)
        assert target.poll() is None, "detaching left the process running"
    finally:
        stop_process(target)


@pytest.mark.skipif(
    sys.version_info < (3, 14) and injection_tool_missing(),
    reason="before CPython 3.14 debugpy attaches with gdb",
)
async def test_children_of_an_attached_process_run_and_still_do_after_the_detach(tmp_path):
    target = start(str(STARTS_CHILDREN), str(tmp_path))

    async def children_run():
        ran = [tmp_path / f"{way}.ran" for way in ("subprocess", "multiprocessing", "fork")]
        for child in ran:
            child.unlink(missing_ok=True)
            child.with_suffix(".ask").touch()
        await settled(lambda: all(child.exists() for child in ran))
        return [child.stem for child in ran if child.exists()]

    try:
        async with debug_client() as client:
            info = await call(client, "debug_attach", pid=target.pid, timeoutMs=30000)
            assert (info["mode"], info["state"]) == ("Debug", "Running")
            assert await children_run() == ["subprocess", "multiprocessing", "fork"]
            # A forked child inherits the breakpoints, but no debugger that could resume it.
            line = 'Path(path).write_text("ran", encoding="utf-8")'
            assert (await call(client, "set_breakpoint", file=str(STARTS_CHILDREN), content=line))["verified"]
            assert await children_run() == ["subprocess", "multiprocessing", "fork"]
            assert await call(client, "close_session") == "closed"
            assert await children_run() == ["subprocess", "multiprocessing", "fork"]
        assert target.poll() is None
    finally:
        stop_process(target)


@needs_314
async def test_a_debugger_that_goes_away_leaves_the_session_faulted_and_the_target_running(tmp_path):
    printed = tmp_path / "printed"
    with printed.open("w") as sink:
        target = start(
            "-c",
            "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.05)\n",
            stdout=sink,
        )
    try:
        async with debug_client() as client:
            await call(client, "debug_attach", pid=target.pid)
            await call(client, "pause")
            assert (await call(client, "wait_for_any_stop", timeoutMs=15000))["stop"]["reason"] == "Pause"
            [adapter] = adapters()
            held = printed.stat().st_size
            await anyio.sleep(0.5)
            assert printed.stat().st_size == held, "the target is held stopped"
            os.kill(adapter, signal.SIGKILL)
            status = await status_until(client, lambda status: status["state"] == "Faulted")
            assert status["state"] == "Faulted"
            assert "connection to the debugger ended" in status["message"]
            assert "lost its connection" in await error(client, "get_threads")
            runs = await settled(lambda: printed.stat().st_size > held)
            assert runs, "without its debugger the target runs again"
            assert await call(client, "close_session") == "closed"
        assert target.poll() is None
    finally:
        stop_process(target)


@needs_314
async def test_an_attach_to_a_busy_main_thread_completes_by_itself():
    target = start("-c", "import time\ntime.sleep(6)\nwhile True:\n    time.sleep(0.05)\n")
    try:
        async with debug_client() as client:
            info = await call(client, "debug_attach", pid=target.pid, timeoutMs=200)
            assert info["debuggerPending"] is True
            assert info["mode"] == "Observe"
            assert "still waiting for the debugger" in await error(client, "get_threads")
            status = await status_until(client, lambda status: status["mode"] == "Debug")
            assert "debuggerPending" not in status
            assert status["state"] == "Running"
            assert status["capabilities"]["debugger"] == {"available": True}
    finally:
        stop_process(target)


@needs_314
async def test_an_attach_that_never_completes_leaves_the_session_observed_with_a_message(monkeypatch):
    monkeypatch.setattr(engine, "ATTACH_GIVE_UP_SECONDS", 2.0)  # debugpy's wait, normally a minute
    target = start("-c", "import time; time.sleep(60)")
    try:
        async with debug_client() as client:
            assert (await call(client, "debug_attach", pid=target.pid, timeoutMs=200))["debuggerPending"]
            status = await status_until(client, lambda status: "debuggerPending" not in status)
            assert status["mode"] == "Observe"
            assert "The debugger never answered" in status["message"]
            assert "observed only" in await error(client, "get_threads")
        assert target.poll() is None
    finally:
        stop_process(target)


@needs_314
async def test_a_session_closed_while_its_attach_is_pending_leaves_the_process_running():
    target = start("-c", "import time; time.sleep(60)")
    try:
        async with debug_client() as client:
            assert (await call(client, "debug_attach", pid=target.pid, timeoutMs=200))["debuggerPending"]
            assert await call(client, "close_session") == "closed"
            assert await call(client, "list_sessions") == []
        assert target.poll() is None
    finally:
        stop_process(target)


@needs_314
async def test_a_target_with_remote_debugging_switched_off_is_refused_at_once():
    target = start(str(APP), "forever", env={**os.environ, "PYTHON_DISABLE_REMOTE_DEBUG": "1"})
    try:
        async with debug_client() as client:
            refused = await error(client, "debug_attach", pid=target.pid)
            assert "debugpy could not load its debugger" in refused
            assert "remote debugging switched off" in refused
            status = await call(client, "session_status")
            assert (status["mode"], status["state"]) == ("Observe", "Running")
        assert target.poll() is None
    finally:
        stop_process(target)


async def test_a_process_that_ends_while_its_attach_is_prepared_is_not_attached_to(monkeypatch):
    target = start(str(APP), "forever")

    def ends_now(session):  # the last check before the adapter starts: the process goes
        stop_process(target)
        return None

    monkeypatch.setattr(debug_tools, "_attach_obstacle", ends_now)
    async with debug_client() as client:
        said = await error(client, "debug_attach", pid=target.pid)
        assert said.endswith(f"Process {target.pid} ended while the attach was being prepared.")
        assert adapters() == []


async def test_a_python_under_another_name_cannot_drive_an_attach(tmp_path):
    renamed = tmp_path / "service"
    shutil.copy(os.path.realpath(sys.executable), renamed)
    target = start(str(APP), "forever", executable=str(renamed))
    try:
        async with debug_client() as client:
            observed = await call(client, "attach", pid=target.pid)
            reason = observed["capabilities"]["debugger"]["reason"]
            assert "does not run a python executable" in reason
            assert (await error(client, "debug_attach", pid=target.pid)).endswith(reason)
    finally:
        stop_process(target)


# -- whatever ends a call or a session, nothing is left behind --------------------------------


def running(token: str) -> list[int]:
    """Live processes (not zombies) whose command line holds ``token``."""
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            command = Path(f"/proc/{name}/cmdline").read_bytes()
            stat = Path(f"/proc/{name}/stat").read_text(encoding="utf-8")
        except OSError:
            continue
        if token.encode() in command and stat[stat.rfind(")") + 2] not in "ZX":
            found.append(int(name))
    return found


async def settled(check, seconds: float = 15.0) -> bool:
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            return False
        await anyio.sleep(0.1)
    return True


async def given_up(client, tool, seconds: float, **arguments) -> None:
    """Calls a tool and gives up after ``seconds``: the client cancels the request."""
    with pytest.raises(MCPError, match="Timed out"):
        await client.call_tool(tool, arguments, read_timeout_seconds=seconds)


async def test_a_cancelled_launch_leaves_no_adapter_no_program_and_no_session(tmp_path):
    token = f"cancelled-launch-{os.getpid()}"
    async with debug_client() as client:
        options = {"program": str(APP), "args": ["forever", token], "python": sys.executable}
        await given_up(client, "debug_launch", 0.5, stopAtEntry=True, **options)
        assert await settled(lambda: not adapters() and not running(token)), (adapters(), running(token))
        assert await call(client, "list_sessions") == []
        # The server still works.
        info = await call(client, "debug_launch", stopAtEntry=True, **options)
        assert info["state"] == "Stopped"


async def test_a_cancelled_restart_leaves_the_session_exited_and_nothing_running():
    token = f"cancelled-restart-{os.getpid()}"
    async with debug_client() as client:
        await launch(client, "forever", token, stopAtEntry=True)
        await given_up(client, "restart_debugging", 0.5)
        assert await settled(lambda: not adapters() and not running(token)), (adapters(), running(token))
        status = await call(client, "session_status")
        assert (status["mode"], status["state"]) == ("Debug", "Exited")
        again = await call(client, "restart_debugging")  # and it can be run again
        assert again["state"] == "Stopped"


@needs_314
async def test_a_cancelled_attach_leaves_no_adapter_and_the_process_can_be_attached_again():
    code = "import time\ntime.sleep(6)\nprint('awake', flush=True)\nwhile True:\n    time.sleep(0.05)\n"
    target = start("-c", code, stdout=subprocess.PIPE)
    try:
        async with debug_client() as client:
            await given_up(client, "debug_attach", 1.0, pid=target.pid, timeoutMs=20000)
            assert await settled(lambda: not adapters()), adapters()
            status = await call(client, "session_status")
            assert (status["mode"], status["state"]) == ("Observe", "Running")
            assert "debuggerPending" not in status
            # The target's main thread runs Python again.
            assert await anyio.to_thread.run_sync(read_line, target) == b"awake\n"
            info = await call(client, "debug_attach", pid=target.pid)
            assert (info["mode"], info["state"]) == ("Debug", "Running")
            assert len(adapters()) == 1
            assert await call(client, "pause") == "pausing"
            assert (await call(client, "wait_for_any_stop", timeoutMs=15000))["stop"]["reason"] == "Pause"
        assert target.poll() is None
    finally:
        stop_process(target)
        target.stdout.close()


async def test_closing_or_restarting_a_session_ends_the_calls_waiting_on_it():
    async with debug_client() as client:
        await launch(client, "forever", stopAtEntry=True)
        for ending, said in (("restart_debugging", "restarted"), ("close_session", "closed")):
            began = time.monotonic()
            waiting = asyncio.create_task(client.call_tool("continue", {"timeoutMs": 120000}))
            await anyio.sleep(1)  # it waits: the program runs forever
            assert not waiting.done()
            await call(client, ending)
            with anyio.fail_after(15):
                result = await waiting
            assert result.is_error, result.content[0].text
            assert f"was {said} while this call waited" in result.content[0].text
            assert time.monotonic() - began < 20
            if ending == "restart_debugging":  # the restarted program is held at its entry again
                assert (await call(client, "session_status"))["state"] == "Stopped"


async def test_a_value_changed_by_evaluate_is_shown_changed():
    async with debug_client() as client:
        await launch(client, stopAtEntry=True)
        await call(client, "set_breakpoint", file=str(APP), content=content("PRICE_LINE"))
        await call(client, "continue")
        [frame, *_] = await call(client, "get_callstack")
        locals_ = (await call(client, "get_scopes", frameId=frame["id"]))[0]["variablesReference"]

        def items(page):
            return next(item["value"] for item in page["items"] if item["name"] == "items")

        assert items(await call(client, "get_variables", variablesReference=locals_)) == "[1, 2, 0]"
        await call(client, "evaluate", expression="items.append(99)")
        assert items(await call(client, "get_variables", variablesReference=locals_)) == "[1, 2, 0, 99]"


async def test_evaluate_results_are_bounded():
    async with debug_client() as client:
        await launch(client, stopAtEntry=True)
        result = await client.call_tool("evaluate", {"expression": "1", "context": "clipboard"})
        assert result.is_error  # the one context in which debugpy does not shorten a value
        big = await call(client, "evaluate", expression="'x' * 10_000_000")
        assert len(big["result"]) <= engine.RESULT_CHARS
        assert (await call(client, "evaluate", expression="6 * 7"))["result"] == "42"  # still answers


async def test_a_debugger_that_stops_answering_is_closed_and_its_session_faulted(monkeypatch):
    monkeypatch.setattr(engine, "REQUEST_SECONDS", 2.0)
    async with debug_client() as client:
        info = await launch(client, stopAtEntry=True)
        said = await error(client, "evaluate", expression="__import__('time').sleep(60)")
        assert "did not answer 'evaluate' within 2 s" in said
        status = await call(client, "session_status")
        assert (status["state"], status["message"]) == ("Faulted", said.partition(": ")[2])
        assert await settled(lambda: not adapters()), adapters()
        assert await ended(info["pid"]), "a launched process ends with its debugger"
        assert "lost its connection" in await error(client, "get_threads")
        assert await call(client, "close_session") == "closed"


async def test_turning_auto_attach_off_applies_to_sessions_started_or_restarted_afterwards():
    async with debug_client(allow_auto_attach=True) as client:
        await call(client, "set_auto_attach", enabled=True)
        await launch(client, stopAtEntry=True)
        [adapter] = adapters()
        assert len(listening(adapter)) == 2  # also the port child processes connect to
        await call(client, "set_auto_attach", enabled=False)
        assert len(listening(adapter)) == 2  # this session keeps it until it ends or restarts
        await call(client, "restart_debugging")
        [adapter] = adapters()
        assert len(listening(adapter)) == 1


async def test_what_was_read_while_the_target_resumed_is_not_kept():
    async with debug_client() as client:
        await launch(client, stopAtEntry=True)
        await call(client, "set_breakpoint", file=str(APP), content=content("PRICE_LINE"))
        await call(client, "continue")
        [frame, *_] = await call(client, "get_callstack")
        locals_ = (await call(client, "get_scopes", frameId=frame["id"]))[0]["variablesReference"]
        read, resumed = await asyncio.gather(
            client.call_tool("get_variables", {"variablesReference": locals_}),
            client.call_tool("continue", {}),
        )
        assert not resumed.is_error
        if not read.is_error:  # read before the resume: its references ended with it
            for item in json.loads(read.content[0].text)["items"]:
                if item["variablesReference"]:
                    said = await error(client, "get_variables", variablesReference=item["variablesReference"])
                    assert "is not valid now" in said
        else:
            assert "resumed while this call ran" in read.content[0].text


async def test_two_steps_at_once_resume_the_target_once():
    async with debug_client() as client:
        await launch(client, stopAtEntry=True)
        thread = (await call(client, "session_status"))["stop"]["threadId"]
        first, second = await asyncio.gather(
            client.call_tool("step_over", {"threadId": thread}),
            client.call_tool("step_over", {"threadId": thread}),
        )
        assert sorted([first.is_error, second.is_error]) == [False, True]
        refused = (first if first.is_error else second).content[0].text
        assert (
            "is running: this needs the target stopped" in refused or "resumed while this call ran" in refused
        )


def _children(pid: int, marker: bytes) -> list[int]:
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit() and _parent(int(name)) == pid:
            with contextlib.suppress(OSError):
                if marker in Path(f"/proc/{name}/cmdline").read_bytes():
                    found.append(int(name))
    return found


@pytest.mark.parametrize("busy", [False, True], ids=["idle", "evaluating"])
@pytest.mark.parametrize("signal_number", [signal.SIGTERM, signal.SIGKILL])
async def test_a_server_that_dies_takes_its_adapter_and_its_launched_program_with_it(signal_number, busy):
    command = StdioServerParameters(
        command=sys.executable, args=["-m", "pyvoyant", "--profile", "debug"], env=dict(os.environ)
    )
    seen: dict[str, int] = {}
    with contextlib.suppress(Exception):  # the client finds its server gone
        async with Client(command) as client:
            seen["program"] = (await launch(client, "forever", stopAtEntry=busy))["pid"]
            [seen["server"]] = _children(os.getpid(), b"pyvoyant\0--profile")
            [seen["adapter"]] = _children(seen["server"], b"debugpy.adapter")
            if busy:  # debugpy is busy in the target when its server goes

                async def evaluate_for_long() -> None:
                    with contextlib.suppress(Exception):  # it ends with the server
                        await client.call_tool("evaluate", {"expression": "__import__('time').sleep(600)"})

                evaluating = asyncio.create_task(evaluate_for_long())
                await anyio.sleep(1)
                seen["finished evaluating"] = int(evaluating.done())
            os.kill(seen["server"], signal_number)
    assert {"program", "server", "adapter"} <= set(seen), seen
    assert seen.get("finished evaluating", 0) == 0, "the evaluate was meant to keep debugpy busy"
    assert await ended(seen["adapter"]), "the adapter outlived its server"
    assert await ended(seen["program"]), "the launched program outlived its server"


async def test_auto_attach_opens_its_port_only_if_the_server_was_started_allowing_it():
    async with debug_client() as client:
        refused = await error(client, "set_auto_attach", enabled=True)
        assert "--allow-auto-attach" in refused
        assert await call(client, "set_auto_attach", enabled=False) == "off"
        await launch(client, stopAtEntry=True)
        [adapter] = adapters()
        assert len(listening(adapter)) == 1  # no port for child processes
    with pytest.raises(ValueError, match="debug profile only"):
        build_server("observe", allow_auto_attach=True)


# A parent that starts the adapter's bootstrap as the server does, reports its pid, and
# waits. The adapter's stdin and stdout come from the test, so the parent's end closes
# neither: only the bootstrap's own guard can end the adapter.
PARENT = """\
import os, subprocess, sys
child = subprocess.Popen(
    [sys.executable, "-I", "-c", sys.argv[1], sys.argv[2], "no-children", str(os.getpid())],
    stdin=int(sys.argv[3]), stdout=int(sys.argv[4]),
)
print(child.pid, flush=True)
child.wait()
"""


def answers(stdin: int, stdout: int) -> bool:
    """Whether the adapter answers a request: its main loop runs, past the bootstrap's guard."""
    body = json.dumps({"seq": 1, "type": "request", "command": "initialize", "arguments": {}}).encode()
    os.write(stdin, b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
    readable, _, _ = select.select([stdout], [], [], 30)
    return bool(readable) and os.read(stdout, 4096).startswith(b"Content-Length")


@pytest.mark.parametrize("ctypes_usable", [True, False], ids=["parent-death-signal", "parent-watch"])
async def test_an_adapter_ends_when_its_server_dies_even_without_ctypes(ctypes_usable):
    bootstrap = engine.ADAPTER_BOOTSTRAP
    if not ctypes_usable:  # as in a target's interpreter built without it
        bootstrap = bootstrap.replace("    import ctypes\n", "    import ctypes_missing_here as ctypes\n")
        assert bootstrap != engine.ADAPTER_BOOTSTRAP
    home = os.path.dirname(os.path.dirname(debugpy.__file__))
    stdin_read, stdin_write = os.pipe()  # both pipes held open here for the whole test
    stdout_read, stdout_write = os.pipe()
    try:
        parent = subprocess.Popen(
            [sys.executable, "-c", PARENT, bootstrap, home, str(stdin_read), str(stdout_write)],
            stdout=subprocess.PIPE,
            pass_fds=(stdin_read, stdout_write),
        )
        adapter = int(parent.stdout.readline())
        assert answers(stdin_write, stdout_read), "the adapter is meant to be running"
        parent.kill()
        parent.wait()
        assert await ended(adapter, 5.0), "the adapter outlived its server"
    finally:
        for end in (stdin_read, stdin_write, stdout_read, stdout_write):
            os.close(end)


def debugpy_mapped(pid: int) -> bool:
    """Whether debugpy's compiled modules are mapped in the process: Python never unloads them."""
    return "/debugpy/" in Path(f"/proc/{pid}/maps").read_text(encoding="utf-8")


@needs_314
async def test_a_detached_target_keeps_debugpy_loaded_but_none_of_its_threads(tmp_path):
    printed = tmp_path / "printed"
    with printed.open("w") as sink:
        target = start(
            "-c",
            "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.1)\n",
            stdout=sink,
        )
    try:
        async with debug_client() as client:
            assert not debugpy_mapped(target.pid)
            await call(client, "debug_attach", pid=target.pid)
            threads = {thread["name"] for thread in (await call(client, "get_stacks"))["items"]}
            assert "pydevd.Reader" in threads, threads
            held = printed.stat().st_size
            assert await settled(lambda: printed.stat().st_size > held)
            # An attached process's output is not copied: it goes where it always went.
            assert (await call(client, "get_output"))["text"] == ""

            assert await call(client, "close_session") == "closed"
            assert debugpy_mapped(target.pid)  # debugpy stays loaded in the process...
            await call(client, "attach", pid=target.pid)
            with anyio.fail_after(15):  # ...but none of its threads is left running
                while True:
                    threads = {thread["name"] for thread in (await call(client, "get_stacks"))["items"]}
                    if threads == {"MainThread"}:
                        break
                    await anyio.sleep(0.1)
            again = await call(client, "debug_attach", pid=target.pid)
            assert (again["mode"], again["state"]) == ("Debug", "Running")
            assert await call(client, "close_session") == "closed"
        assert target.poll() is None
    finally:
        stop_process(target)


@needs_314
async def test_the_script_of_an_abandoned_attach_runs_later_and_only_complains_in_the_target(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(engine, "ATTACH_GIVE_UP_SECONDS", 2.0)  # debugpy's wait, normally a minute
    printed = tmp_path / "printed"
    with printed.open("w") as sink:
        target = start(
            "-c",
            "import time\ntime.sleep(6)\nprint('awake', flush=True)\nwhile True:\n    time.sleep(0.05)\n",
            stdout=sink,
            stderr=sink,
        )
    try:
        async with debug_client() as client:
            assert (await call(client, "debug_attach", pid=target.pid, timeoutMs=200))["debuggerPending"]
            status = await status_until(client, lambda status: "debuggerPending" not in status)
            assert status["mode"] == "Observe" and "may still run in the target later" in status["message"]
            with anyio.fail_after(20):
                while "awake" not in printed.read_text(encoding="utf-8"):
                    await anyio.sleep(0.2)
            # The script ran once the main thread woke, found nobody listening, and said so
            # on the target's own stderr; the process runs on, and can be attached again.
            await settled(lambda: "ConnectionRefusedError" in printed.read_text(encoding="utf-8"))
            said = printed.read_text(encoding="utf-8")
            assert "Error executing debugger script" in said and "ConnectionRefusedError" in said, said[
                -2000:
            ]
            assert target.poll() is None
            assert (await call(client, "session_status"))["mode"] == "Observe"
            again = await call(client, "debug_attach", pid=target.pid)
            assert (again["mode"], again["state"]) == ("Debug", "Running")
    finally:
        stop_process(target)


@pytest.mark.skipif(
    injection_tool_missing() or sys.version_info >= (3, 14),
    reason="needs CPython < 3.14 with gdb installed (CI installs gdb for one version)",
)
async def test_before_314_the_attach_goes_through_gdb_which_holds_the_target_meanwhile(tmp_path):
    printed = tmp_path / "printed"
    ticker = "import time\nwhile True:\n    print(time.monotonic(), flush=True)\n    time.sleep(0.005)\n"
    with printed.open("w") as sink:
        target = start("-c", ticker, stdout=sink)
    try:
        async with debug_client() as client:
            assert (await call(client, "attach", pid=target.pid))["capabilities"]["debugger"] == {
                "available": True
            }
            info = await call(client, "debug_attach", pid=target.pid, timeoutMs=30000)
            assert (info["mode"], info["state"]) == ("Debug", "Running")
            await call(client, "pause")
            assert (await call(client, "wait_for_any_stop", timeoutMs=15000))["stop"]["reason"] == "Pause"
            await call(client, "continue", timeoutMs=300)
            assert await call(client, "close_session") == "closed"
        await anyio.sleep(0.5)
        assert target.poll() is None
        moments = [float(row) for row in printed.read_text(encoding="utf-8").split()]
        held = max(later - earlier for earlier, later in itertools.pairwise(moments))
        # The target ticks every 5 ms; while gdb injects, it does not tick at all.
        assert held > 0.1, held
    finally:
        stop_process(target)
