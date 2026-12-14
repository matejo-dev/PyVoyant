"""Line probes against the real target, from another container, through the real entry point.

The target (target/hang.py) runs as an unprivileged user in its own container; its
main thread runs an event loop with a ticker, so an injected script runs within a tick.
Probes need CPython 3.14: on older targets the tools must say so, with the reason that
session_status gives.
"""

import os
import time
from itertools import pairwise

import pytest

from .test_observe import EXPECT_STACKS, SOURCE, TARGET_PYTHON, call, client, process_state, target

__all__ = ["client"]  # the fixture, shared with the observe tests

PROBES = EXPECT_STACKS and TARGET_PYTHON == "3.14"
PROBE_LINE = next(n for n, row in enumerate(SOURCE.read_text().splitlines(), 1) if "PROBE_LINE" in row)
CONTENT = "total = order_id * 3  # PROBE_LINE"


async def error(client, tool, **arguments) -> str:
    result = await client.call_tool(tool, arguments)
    assert result.is_error
    return result.content[0].text


async def listed(client) -> list[dict]:
    """Every probe of the session: list_probes returns a page."""
    return (await call(client, "list_probes"))["items"]


async def closed(client) -> bool:
    """close_session answers in plain text, not JSON."""
    result = await client.call_tool("close_session", {})
    return not result.is_error and result.content[0].text == "closed"


def directories(pid: int) -> set[str]:
    return {name for name in os.listdir(f"/proc/{pid}/root/tmp") if name.startswith("pyvoyant-")}


@pytest.mark.skipif(not PROBES, reason="probes need a CPython 3.14 target and a server that can reach it")
async def test_a_probe_captures_the_live_target_without_stopping_it_and_leaves_nothing_behind(client):
    process = await target(client)
    pid = process["pid"]
    before = directories(pid)
    session = await call(client, "attach", pid=pid)
    assert session["capabilities"]["probes"] == {"available": True}
    probe = await call(client, "set_probe", file="hang.py", content=CONTENT, intervalMs=200, maxCaptures=3)
    assert (probe["state"], probe["functions"], probe["line"]) == ("Armed", ["checkout"], PROBE_LINE)
    assert probe["file"] == "/srv/hang.py" and probe["installMs"] >= 0
    (made,) = directories(pid) - before
    found = os.stat(f"/proc/{pid}/root/tmp/{made}")
    assert (found.st_uid, found.st_mode & 0o777) == (1000, 0o700)  # the target's user, owner-only
    deadline = time.monotonic() + 30
    taken: list = []
    after = 0
    while True:
        page = await call(client, "get_captures", afterSeq=after, timeoutMs=5000)
        taken += page["items"]
        after = page["nextSeq"]
        state = process_state(pid)
        assert state["TracerPid"] == "0" and not state["State"].startswith(("t", "T"))
        if page["ended"] or time.monotonic() > deadline:
            break
    assert page["ended"] and len(taken) == 3 and page["dropped"] == 0
    first = taken[0]
    values = {v["name"]: v["value"] for v in first["locals"]}
    assert values["customer"] == "'acme'" and values["card_token"] == "<redacted>"
    assert int(values["order_id"]) > 0 and "total" not in values
    assert [f["function"] for f in first["stack"][:2]] == ["checkout", "tick"]
    assert first["threadName"] == "MainThread" and first["osThreadId"] == pid
    assert all(later["time"] > earlier["time"] for earlier, later in pairwise(taken))
    (ended,) = await listed(client)
    assert (ended["state"], ended["endReason"], ended["captured"]) == ("Ended", "MaxCaptures", 3)
    assert await closed(client)
    assert directories(pid) == before
    assert process_state(pid)["State"][0] in "RS"


@pytest.mark.skipif(not PROBES, reason="probes need a CPython 3.14 target and a server that can reach it")
async def test_a_removed_probe_stops_and_a_wrong_line_says_why(client):
    pid = (await target(client))["pid"]
    await call(client, "attach", pid=pid)
    probe = await call(client, "set_probe", file="srv/hang.py", line=PROBE_LINE, intervalMs=100)
    assert probe["state"] == "Armed"
    assert (await call(client, "get_captures", timeoutMs=5000))["items"]
    removed = await call(client, "remove_probe", probeId=probe["probeId"])
    assert (removed["state"], removed["endReason"]) == ("Ended", "Removed")
    failed = await call(client, "set_probe", file="hang.py", content="def checkout(order_id, customer):")
    assert (failed["state"], failed["endReason"]) == ("Ended", "Failed")
    assert "starts a function" in failed["error"]
    missing = await call(client, "set_probe", file="other/hang.py", line=3)
    assert "loaded files with that name: /srv/hang.py" in missing["error"]
    assert await closed(client)


@pytest.mark.skipif(PROBES, reason="this target supports probes")
async def test_without_probes_the_tools_refuse_with_the_reason_status_gives(client):
    pid = (await target(client))["pid"]
    session = await call(client, "attach", pid=pid)
    probes = session["capabilities"]["probes"]
    assert probes["available"] is False
    if EXPECT_STACKS:
        version = session["python"]["version"]
        assert probes["reason"] == f"Line probes need CPython 3.14 or newer; this target runs {version}."
    else:
        # The server may not enter another user's filesystem view without CAP_SYS_PTRACE.
        assert probes["reason"].startswith("The helper that installs probes cannot run: ")
        assert "Permission denied" in probes["reason"]
    message = await error(client, "set_probe", file="hang.py", content=CONTENT)
    assert message.endswith(probes["reason"])
    assert await listed(client) == []
    if EXPECT_STACKS:  # without CAP_SYS_PTRACE this server cannot look, which is the point
        assert not directories(pid)  # nothing was made in the target
