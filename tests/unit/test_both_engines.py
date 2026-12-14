"""Line probes and the debugger in one session: the rules of docs/tool-contract.md,
"Observe tools in a debug session", driven for real (debugpy, injected probe agent).

Needs CPython 3.14 (probes) and root with CAP_SYS_PTRACE on Linux, as the probe tests do.
"""

import ast
import contextlib
import subprocess
import sys
import tempfile
from pathlib import Path

import anyio
import pytest

from .conftest import read_line
from .test_debug_profile import (
    APP,
    call,
    content,
    debug_client,
    error,
    launch,
    marker,
    start,
    stop_process,
)
from .test_peer_switch import _can_enter_other_users_processes

pytestmark = [
    pytest.mark.skipif(
        sys.version_info < (3, 14) or not _can_enter_other_users_processes(),
        reason="needs CPython 3.14 and root with CAP_SYS_PTRACE on Linux",
    ),
    pytest.mark.usefixtures("without_coverage"),
]

# A main thread blocked in one C call for a while, then running Python: meanwhile a
# probe stays Pending and an attach stays pending.
BLOCKED = """\
import time


def handle(number):
    return number * 2  # PROBED


print("ready", flush=True)
time.sleep(BLOCKED_SECONDS)
while True:
    handle(1)
    time.sleep(0.05)
"""
PROBED_LINE = BLOCKED.splitlines().index("    return number * 2  # PROBED") + 1


@contextlib.contextmanager
def blocked_target(seconds: float):
    folder = tempfile.mkdtemp(dir="/tmp")
    script = Path(folder) / "blocked.py"
    script.write_text(BLOCKED.replace("BLOCKED_SECONDS", str(seconds)), encoding="utf-8")
    target = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE)
    try:
        assert read_line(target) == b"ready\n"  # its main thread goes into the long sleep
        yield target, str(script)
    finally:
        stop_process(target)
        target.stdout.close()
        script.unlink()
        Path(folder).rmdir()


async def test_probes_wait_for_a_stopped_target_and_a_restart_ends_the_old_process_probes():
    async with debug_client() as client:
        info = await launch(client, "forever")
        assert info["capabilities"]["probes"] == {"available": True}
        ticker = {"file": str(APP), "content": content("TICK_LINE"), "maxCaptures": 1000, "intervalMs": 100}
        first = await call(client, "set_probe", **ticker)
        assert first["state"] == "Armed", first

        await call(client, "set_breakpoint", file=str(APP), content=content("FOREVER_LINE"))
        stop = await call(client, "wait_for_any_stop", timeoutMs=15000)
        assert stop["stop"]["line"] == marker("FOREVER_LINE")
        assert "stopped in the debugger" in await error(client, "set_probe", **ticker)
        assert "stopped in the debugger" in await error(client, "remove_probe", probeId=first["probeId"])

        await call(client, "clear_all_breakpoints")
        assert (await call(client, "continue", timeoutMs=300))["state"] == "Running"
        removed = await call(client, "remove_probe", probeId=first["probeId"])
        assert (removed["state"], removed["endReason"]) == ("Ended", "Removed")

        second = await call(client, "set_probe", **ticker)
        assert second["state"] == "Armed", second
        captured = await call(client, "get_captures", probeId=second["probeId"], timeoutMs=5000)
        assert captured["items"], "the armed probe captured in the launched process"
        old_pid = info["pid"]

        restarted = await call(client, "restart_debugging")
        assert restarted["pid"] != old_pid
        listed = {p["probeId"]: p for p in (await call(client, "list_probes"))["items"]}
        assert listed[second["probeId"]]["endReason"] == "TargetExited"
        kept = await call(client, "get_captures", probeId=second["probeId"])
        assert kept["items"], "the old process's captures stay readable"

        third = await call(client, "set_probe", **ticker)
        assert third["probeId"] not in listed  # numbered after the old ones
        assert third["state"] == "Armed", third  # installed in the new process
        assert await call(client, "close_session") == "closed"


async def test_an_attach_waits_until_no_probe_loader_is_left_to_run():
    with blocked_target(8) as (target, script):
        async with debug_client() as client:
            await call(client, "attach", pid=target.pid)
            pending = await call(client, "set_probe", file=script, line=PROBED_LINE, timeoutMs=0)
            assert pending["state"] == "Pending"
            refused = await error(client, "debug_attach", pid=target.pid)
            assert pending["probeId"] in refused and "Pending or Removing" in refused

            # Withdrawn, but its loader is still scheduled: the debugger's script would replace it.
            await anyio.sleep(1.5)  # the helper has scheduled the loader by now
            await call(client, "remove_probe", probeId=pending["probeId"])
            assert "loader is still scheduled" in await error(client, "debug_attach", pid=target.pid)

            # Once the main thread runs Python the loader runs, and the attach goes through.
            with anyio.fail_after(20):
                while True:
                    result = await client.call_tool("debug_attach", {"pid": target.pid})
                    if not result.is_error:
                        break
                    await anyio.sleep(0.2)
            attached = await call(client, "session_status")
            assert (attached["mode"], attached.get("debuggerPending")) == ("Debug", None)
            later = await call(client, "set_probe", file=script, line=PROBED_LINE)
            assert later["state"] == "Armed", later  # nothing was left stuck by the withdrawal
            await call(client, "close_session")
        assert target.poll() is None, "detaching leaves the process running"


async def test_no_probe_is_set_while_an_attach_is_under_way():
    with blocked_target(60) as (target, script):
        async with debug_client() as client:
            await call(client, "attach", pid=target.pid)
            refusals = []

            async def try_probe():
                await anyio.sleep(1.0)  # within the attach's own timeoutMs
                refusals.append(await error(client, "set_probe", file=script, line=PROBED_LINE))

            async with anyio.create_task_group() as group:
                group.start_soon(try_probe)
                attaching = await call(client, "debug_attach", pid=target.pid, timeoutMs=3000)
            assert attaching["debuggerPending"] is True
            assert "still attaching" in await error(client, "set_probe", file=script, line=PROBED_LINE)
            assert refusals and "still attaching" in refusals[0]
            assert (await call(client, "list_probes"))["items"] == []
            await call(client, "close_session")
        assert target.poll() is None, "closing an attaching session leaves the process running"


AGENT_PROBES = (
    "[(p.calls, p.captured) for p in __import__('sys').modules['_pyvoyant_agent']._probes.values()]"
)


async def test_the_debugger_re_arms_a_quiet_probe_which_still_waits_for_its_interval():
    target = start(str(APP), "forever")
    try:
        async with debug_client() as client:
            await call(client, "attach", pid=target.pid)
            ticker = {
                "file": str(APP),
                "content": content("TICK_LINE"),
                "intervalMs": 3_600_000,
                "ttlMs": 600_000,
            }
            probe = await call(client, "set_probe", **ticker)
            assert probe["state"] == "Armed", probe
            assert len((await call(client, "get_captures", timeoutMs=5000))["items"]) == 1
            await anyio.sleep(1)  # the line is switched off until the interval has passed

            async def calls_and_captures():
                await call(client, "set_breakpoint", file=str(APP), content=content("FOREVER_LINE"))
                await call(client, "wait_for_any_stop", timeoutMs=15000)
                (shown,) = ast.literal_eval(
                    (await call(client, "evaluate", expression=AGENT_PROBES))["result"]
                )
                await call(client, "clear_all_breakpoints")
                assert (await call(client, "continue", timeoutMs=300))["state"] == "Running"
                return shown

            await call(client, "debug_attach", pid=target.pid)
            calls, captured = await calls_and_captures()
            assert calls > 1 and captured == 1  # called again, yet no capture before the interval
            for _ in range(3):
                added = await call(client, "set_breakpoint", file=str(APP), content=content("PRICE_LINE"))
                await call(client, "remove_breakpoint", id=added["id"])
                await anyio.sleep(0.3)
            more_calls, captured = await calls_and_captures()
            assert more_calls > calls and captured == 1  # each change of breakpoints re-arms it
            (listed,) = (await call(client, "list_probes"))["items"]
            assert (listed["state"], listed["captured"]) == ("Armed", 1)
            assert await call(client, "close_session") == "closed"
    finally:
        stop_process(target)
