"""What the server does when the debug adapter misbehaves: refuses, stays silent, goes away.

A healthy debugpy rarely does these things, so a scripted adapter (targets/fake_adapter.py)
stands in for it here, run as a real child process over the same pipes. The server's
handling is what is under test; the behaviour of debugpy itself is measured in
test_debug_profile.py.
"""

import logging
import os
import sys
from pathlib import Path

import anyio
import pytest

from pyvoyant.debug import engine, tools
from pyvoyant.debug.engine import injection_tool_missing

from .test_debug_profile import APP, call, debug_client, error, start, status_until, stop_process

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="the debug profile runs on Linux"),
    pytest.mark.usefixtures("without_coverage"),
]

FAKE = Path(__file__).parent / "targets" / "fake_adapter.py"


@pytest.fixture
def fake_adapter(monkeypatch):
    monkeypatch.setattr(
        engine, "ADAPTER_BOOTSTRAP", f"import runpy; runpy.run_path({str(FAKE)!r}, run_name='__main__')"
    )

    def choose(scenario: str) -> None:
        monkeypatch.setenv("PYV_FAKE_ADAPTER", scenario)

    return choose


async def warned(caplog, text: str, count: int) -> None:
    """Waits until the server has logged `text` `count` times: the reports were handled."""
    with anyio.fail_after(15):
        while sum(text in record.getMessage() for record in caplog.records) < count:
            await anyio.sleep(0.02)


async def run_test(client, tmp_path, timeout_ms=5000):
    arguments = {"target": "x", "cwd": str(tmp_path), "python": sys.executable, "timeoutMs": timeout_ms}
    return await client.call_tool("debug_test", arguments)


@pytest.mark.parametrize(
    ("scenario", "timeout_ms", "said"),
    [
        ("dies", 5000, "The debugger did not start: The debugger's connection has ended."),
        ("silent", 300, "The debugger did not become ready within 0 s."),
        ("refuses", 5000, "The debugger refused to start: cannot start this"),
        ("unconfigured", 5000, "The debugger started without asking for its configuration."),
        ("fails-late", 5000, "The debugger refused to start: the launcher went away"),
        ("never-starts", 300, "The debugger did not finish starting within 0 s."),
        ("no-entry", 300, "The program did not reach its first line within 0 s."),
    ],
)
async def test_a_debugger_that_does_not_start_leaves_no_session(
    fake_adapter, tmp_path, scenario, timeout_ms, said
):
    fake_adapter(scenario)
    async with debug_client() as client:
        result = await run_test(client, tmp_path, timeout_ms)
        assert result.is_error
        assert result.content[0].text.endswith(said)
        assert await call(client, "list_sessions") == []


async def test_odd_answers_are_shown_as_they_are_and_refusals_change_nothing(fake_adapter, tmp_path):
    fake_adapter("odd")
    source = tmp_path / "code.py"
    source.write_text("a = 1\nb = 2\n", encoding="utf-8")
    async with debug_client() as client:
        info = await call(client, "debug_test", target="x", cwd=str(tmp_path), python=sys.executable)
        assert info["stop"] == {"reason": "Exception", "threadId": 1}  # no frame to place it
        assert await call(client, "get_exception_info") == {"typeName": "Boom", "description": "it broke"}
        assert "no frame to evaluate in" in await error(client, "evaluate", expression="x")
        assert await call(client, "get_callstack") == [{"id": 7, "function": "f"}]

        refused = await error(client, "set_function_breakpoint", functionName="f")
        assert "The debugger refused setFunctionBreakpoints: no functions here" in refused
        assert await call(client, "list_breakpoints") == []  # not kept when refused
        added = await call(client, "set_breakpoint", file="code.py", line=1)
        assert added["verified"] is True
        await call(client, "get_threads")  # the adapter moves the breakpoint meanwhile
        assert await call(client, "list_breakpoints") == [
            {"id": added["id"], "verified": False, "file": str(source), "line": 2}
        ]

        assert "The debugger refused continue: cannot continue now" in await error(client, "continue")
        assert (await call(client, "session_status"))["state"] == "Stopped"  # as before
        frames = await call(client, "get_callstack")
        # The adapter reports that the target runs again without being asked, then answers:
        # the answer belongs to a stop that is over, so it is not returned.
        said = await error(client, "get_scopes", frameId=frames[0]["id"])
        assert "resumed while this call ran" in said
        assert "is running" in await error(client, "get_callstack")
        assert "reports no thread to pause" in await error(client, "pause")
        event = await call(client, "wait_for_any_stop", timeoutMs=5000)
        assert event["stop"] == {"reason": "Pause"}
        assert "has no thread of a last stop" in await error(client, "step_over")

        # The process ends without the adapter saying so: the session shows it anyway.
        frames = await call(client, "get_callstack", threadId=1)
        assert (await call(client, "evaluate", expression="1", frameId=frames[0]["id"]))["result"] == "1"
        status = await call(client, "session_status")
        assert status["state"] == "Exited"
        assert "stop" not in status

        gone = await error(client, "step_into", threadId=1)
        assert "has lost its connection" in gone
        status = await call(client, "session_status")
        assert status["state"] == "Exited"


async def test_an_exception_whose_target_ran_on_meanwhile_is_not_reported(fake_adapter, tmp_path):
    fake_adapter("runs-on")
    async with debug_client() as client:
        await call(client, "debug_test", target="x", cwd=str(tmp_path), python=sys.executable)
        assert "resumed while this call ran" in await error(client, "get_exception_info")


async def test_child_processes_that_cannot_be_reached_get_no_session(fake_adapter, tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="pyvoyant")
    fake_adapter("children")
    async with debug_client(allow_auto_attach=True) as client:
        assert await call(client, "set_auto_attach", enabled=True) == "on"
        info = await call(client, "debug_test", target="x", cwd=str(tmp_path), python=sys.executable)
        await warned(caplog, "child process not debugged", 2)
        assert [session["sessionId"] for session in await call(client, "list_sessions")] == [
            info["sessionId"]
        ]


async def test_a_reported_child_that_is_not_below_the_launched_process_is_not_even_connected_to(
    fake_adapter, tmp_path, caplog
):
    caplog.set_level(logging.WARNING, logger="pyvoyant")
    fake_adapter("stranger")  # reports the adapter itself as a child, on a port that answers
    async with debug_client(allow_auto_attach=True) as client:
        assert await call(client, "set_auto_attach", enabled=True) == "on"
        info = await call(client, "debug_test", target="x", cwd=str(tmp_path), python=sys.executable)
        assert await call(client, "set_exception_breakpoints", filters=["uncaught"]) == "ok"
        await warned(caplog, "is not a child of the launched process", 1)
        assert [session["sessionId"] for session in await call(client, "list_sessions")] == [
            info["sessionId"]
        ]
        assert "the server connected" not in (await call(client, "get_output"))["text"]


async def test_the_session_follows_the_debugger_into_a_child_of_the_started_process(fake_adapter, tmp_path):
    fake_adapter("runs-in-child")
    async with debug_client() as client:
        info = await call(client, "debug_test", target="x", cwd=str(tmp_path), python=sys.executable)
        # child -> the started program -> the adapter -> the server, this process
        assert _parent(_parent(_parent(info["pid"]))) == os.getpid()
        assert await call(client, "close_session") == "closed"


async def test_a_pid_the_debugger_reports_from_elsewhere_is_not_taken(fake_adapter, tmp_path):
    fake_adapter("runs-elsewhere")  # reports the adapter's own pid, which is no child of the program
    async with debug_client() as client:
        info = await call(client, "debug_test", target="x", cwd=str(tmp_path), python=sys.executable)
        # the started program -> the adapter -> the server, this process
        assert _parent(_parent(info["pid"])) == os.getpid()
        assert await call(client, "close_session") == "closed"


def _parent(pid: int) -> int:
    with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:
        line = stat.read()
    return int(line[line.rfind(")") + 2 :].split()[1])


@pytest.fixture
def any_version(monkeypatch):
    """Before CPython 3.14 the server refuses an attach without gdb; the scripted
    adapter does not need it, so the refusal is lifted for it."""
    monkeypatch.setattr(tools, "injection_tool_missing", lambda: False)


@pytest.fixture
def sleeper():
    target = start("-c", "import time; time.sleep(60)")
    yield target
    stop_process(target)


@pytest.mark.parametrize(
    ("printed", "said"),
    [
        ("something else went wrong", "Its injector stopped with an error."),
        ("/bin/sh: 1: gdb: not found", "it is not installed here."),
        ('"Remote debugging is not enabled in the remote process"', "so sys.remote_exec refused."),
        ('"Remote debugging support has not been compiled in"', "so sys.remote_exec refused."),
    ],
)
async def test_a_failed_injection_is_reported_at_once_with_its_cause(
    fake_adapter, any_version, sleeper, printed, said
):
    fake_adapter(f"inject:{printed}")
    async with debug_client() as client:
        refused = await error(client, "debug_attach", pid=sleeper.pid)
        assert f"debugpy could not load its debugger into process {sleeper.pid}." in refused
        assert refused.endswith(said)
        assert (await call(client, "session_status"))["mode"] == "Observe"


@pytest.mark.parametrize(("installed", "missing"), [("lldb", True), ("gdb", False)])
def test_only_gdb_counts_as_a_way_to_inject_before_314(monkeypatch, installed, missing):
    monkeypatch.setattr(
        engine.shutil, "which", lambda name: f"/usr/bin/{name}" if name == installed else None
    )
    assert engine.injection_tool_missing() is missing


# Where debugpy can attach here (CPython 3.14, or gdb installed), test_debug_profile.py
# drives these same situations with the real adapter.
needs_scripted_attach = pytest.mark.skipif(
    sys.version_info >= (3, 14) or not injection_tool_missing(),
    reason="the real adapter's attach is tested on this version",
)


@needs_scripted_attach
async def test_a_pending_attach_completes_when_the_adapter_is_ready(fake_adapter, any_version, sleeper):
    fake_adapter("attach-late:1")
    async with debug_client() as client:
        info = await call(client, "debug_attach", pid=sleeper.pid, timeoutMs=200)
        assert (info["mode"], info["debuggerPending"]) == ("Observe", True)
        assert "still waiting for the debugger" in await error(client, "get_threads")
        status = await status_until(client, lambda status: status["mode"] == "Debug")
        assert (status["mode"], status["state"]) == ("Debug", "Running")
        assert (await call(client, "debug_attach", pid=sleeper.pid))["sessionId"] == info["sessionId"]
        # A relative file is taken from the target's own working directory.
        relative = os.path.relpath(APP, os.readlink(f"/proc/{sleeper.pid}/cwd"))
        assert (await call(client, "set_breakpoint", file=relative, line=1))["file"] == str(APP)
        assert "was not launched by this server" in await error(client, "restart_debugging")


@needs_scripted_attach
async def test_a_pending_attach_the_adapter_gives_up_leaves_the_session_observed(
    fake_adapter, any_version, sleeper
):
    fake_adapter("attach-gives-up")
    async with debug_client() as client:
        assert (await call(client, "debug_attach", pid=sleeper.pid, timeoutMs=200))["debuggerPending"]
        status = await status_until(client, lambda status: "debuggerPending" not in status)
        assert status["mode"] == "Observe"
        assert "Timed out waiting for debug server to connect" in status["message"]
    assert sleeper.poll() is None


@needs_scripted_attach
async def test_closing_during_a_pending_attach_leaves_the_process_running(fake_adapter, any_version, sleeper):
    fake_adapter("attach-late:30")
    async with debug_client() as client:
        assert (await call(client, "debug_attach", pid=sleeper.pid, timeoutMs=200))["debuggerPending"]
        assert await call(client, "close_session") == "closed"
    assert sleeper.poll() is None


@needs_scripted_attach
async def test_an_adapter_lost_while_attached_leaves_the_session_faulted(fake_adapter, any_version, sleeper):
    fake_adapter("attach-drops")
    async with debug_client() as client:
        assert (await call(client, "debug_attach", pid=sleeper.pid))["mode"] == "Debug"
        assert "lost its connection" in await error(client, "pause")
        status = await call(client, "session_status")
        assert status["state"] == "Faulted"
        assert "connection to the debugger ended" in status["message"]
        assert "lost its connection" in await error(client, "get_threads")
        assert await call(client, "close_session") == "closed"
    assert sleeper.poll() is None


async def test_an_interpreter_that_does_not_answer_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(tools, "VERSION_SECONDS", 0.3)
    stuck = tmp_path / "python"
    stuck.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    stuck.chmod(0o755)
    async with debug_client() as client:
        refused = await error(client, "debug_launch", module="app", python=str(stuck))
        assert "answered 'nothing' and failed" in refused
