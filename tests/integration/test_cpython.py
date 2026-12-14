"""CPython behaviours the server's design relies on, checked on the target's CPython.

The server depends on how CPython schedules injected scripts, re-arms monitoring
events and exposes a blocked event loop (docs/tool-contract.md). These checks run that
CPython directly, on every architecture CI runs, so that a release that changes one of
them fails here instead of silently breaking probes or the arbitration between probes
and the debugger.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

INTERPRETER = "/opt/target-python/bin/python3"  # the target's CPython (see the Dockerfile)
TARGET_PYTHON = tuple(int(part) for part in os.environ.get("TARGET_PYTHON", "0.0").split("."))
EXPECT_STACKS = os.environ.get("EXPECT_STACKS", "yes") == "yes"


def run_check(code: str, work: Path) -> None:
    """Runs ``code`` with the target's CPython, in the folder ``work``; it exits non-zero with
    the reason on failure."""
    done = subprocess.run([INTERPRETER, "-c", code, str(work)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr


PENDING_SCRIPT = """\
import os, subprocess, sys, time

work = sys.argv[1]
ready = os.path.join(work, "ready")
# The target marks itself ready on the line before a long C call: from then on nothing
# runs on its main thread until the call returns.
target = subprocess.Popen([sys.executable, "-c", (
    f"import time\\nopen({ready!r}, 'w').close()\\ntime.sleep(5)\\n"
    "for _ in range(40): time.sleep(0.05)"
)])
deadline = time.monotonic() + 30
while not os.path.exists(ready):
    if time.monotonic() > deadline:
        sys.exit("the target did not start")
    time.sleep(0.02)
time.sleep(0.5)  # into the long call
proofs = []
for name in ("first", "second"):
    script, proof = os.path.join(work, name + ".py"), os.path.join(work, name + ".ran")
    with open(script, "w", encoding="utf-8") as file:
        file.write(f"open({proof!r}, 'w').close()\\n")
    sys.remote_exec(target.pid, script)
    proofs.append(proof)
target.wait(timeout=60)
ran = [os.path.exists(proof) for proof in proofs]
if ran != [False, True]:
    sys.exit(f"expected only the second script to run, ran (first, second) = {ran}")
"""

RE_ARMING = """\
import sys

M = sys.monitoring
first, second = [tool for tool in (3, 4) if M.get_tool(tool) is None][:2]
hits = {first: 0, second: 0}
lines = {}


def probed():
    value = 1
    return value


def counter(tool):
    def on_line(code, line):
        hits[tool] += 1
        if tool == first:
            lines[line] = lines.get(line, 0) + 1
        return M.DISABLE  # what a probe does after a capture

    return on_line


for tool in (first, second):
    M.use_tool_id(tool, "re-arming check")
    M.register_callback(tool, M.events.LINE, counter(tool))
    M.set_local_events(tool, probed.__code__, M.events.LINE)
probed()
probed()
if hits != {first: 2, second: 2}:
    sys.exit(f"DISABLE did not switch each tool's two lines off: {hits}")
# How a probe re-arms: its own tool's local events, off and on again.
M.set_local_events(first, probed.__code__, 0)
M.set_local_events(first, probed.__code__, M.events.LINE)
probed()
if hits != {first: 4, second: 2}:
    sys.exit(f"re-arming one tool re-armed the other, or not itself: {hits}")
if sorted(lines.values()) != [2, 2]:
    sys.exit(f"re-arming did not re-arm every line of the function: {lines}")
"""

BLOCKED_LOOP = """\
import asyncio, time


async def leaf():
    await asyncio.sleep(3600)


async def blocker():
    await asyncio.sleep(0.2)
    print("blocking", flush=True)
    time.sleep(3600)  # BLOCK_LINE: a synchronous call, the loop stops turning


async def main():
    leaves = [asyncio.create_task(leaf(), name=f"leaf-{number}") for number in range(2)]
    await asyncio.gather(*leaves, asyncio.create_task(blocker(), name="blocker"))


asyncio.run(main())
"""


@pytest.mark.skipif(TARGET_PYTHON < (3, 14), reason="sys.remote_exec needs CPython 3.14")
def test_a_second_scheduled_script_replaces_one_still_waiting(tmp_path):
    # Why the server queues injections, and refuses debug_attach while a probe loader waits.
    run_check(PENDING_SCRIPT, tmp_path)


@pytest.mark.skipif(TARGET_PYTHON < (3, 12), reason="sys.monitoring needs CPython 3.12")
def test_re_arming_one_monitoring_tool_leaves_another_alone_and_re_arms_every_line(tmp_path):
    # Why a probe never disturbs coverage or a debugger in the target, and what re-arming costs.
    run_check(RE_ARMING, tmp_path)


@pytest.mark.skipif(
    TARGET_PYTHON < (3, 14) or not EXPECT_STACKS, reason="needs a server that reads tasks (CPython 3.14)"
)
async def test_tasks_and_stacks_are_read_while_the_event_loop_is_blocked(tmp_path):
    program = tmp_path / "blocked.py"
    program.write_text(BLOCKED_LOOP, encoding="utf-8")
    block_line = next(n for n, row in enumerate(BLOCKED_LOOP.splitlines(), 1) if "BLOCK_LINE" in row)
    child = subprocess.Popen([INTERPRETER, str(program)], stdout=subprocess.PIPE)
    try:
        assert child.stdout.readline() == b"blocking\n"
        time.sleep(0.2)  # into the blocking call
        command = shutil.which("pyvoyant")
        assert command, "the package's command is not installed"
        server = StdioServerParameters(command=command, args=["--profile", "observe"])
        async with Client(server) as client:
            result = await client.call_tool("attach", {"pid": child.pid})
            assert not result.is_error, result.content[0].text
            result = await client.call_tool("list_tasks", {})
            assert not result.is_error, result.content[0].text
            names = {task.get("name") for task in json.loads(result.content[0].text)["items"]}
            assert {"blocker", "leaf-0", "leaf-1"} <= names, names
            result = await client.call_tool("get_stacks", {})
            assert not result.is_error, result.content[0].text
            threads = {t.get("name"): t for t in json.loads(result.content[0].text)["items"]}
            top = threads["MainThread"]["frames"][0]
            assert (top["function"], top["line"]) == ("blocker", block_line), top
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
