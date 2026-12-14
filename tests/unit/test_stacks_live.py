"""get_stacks reading the locals of a real process with the real py-spy.

The value rules of docs/tool-contract.md ("Values read from a target", by get_stacks)
come from py-spy's source; this reads them back from a running process on every CPython
the unit tests run on. Needs root with CAP_SYS_PTRACE on Linux, as CI runs the tests.
"""

import json
import subprocess
import sys
import time

import pytest
from mcp import Client

from pyvoyant.server import build_server

from .test_peer_switch import _can_enter_other_users_processes

pytestmark = pytest.mark.skipif(
    not _can_enter_other_users_processes(), reason="needs root with CAP_SYS_PTRACE on Linux"
)

HOLDER = """\
import sys, time


class Order:
    def __repr__(self):
        raise RuntimeError("never called")


def hold():
    a_float = 2.5
    a_true = True
    a_false = False
    a_none = None
    a_str = "text"
    a_small_int = 42
    a_huge_int = 10 ** 100
    a_list = [1, "two"]
    a_dict = {"k": 1}
    a_tuple = (1, 2)
    some_bytes = b"raw"
    a_set = {1}
    an_order = Order()
    print("holding", flush=True)
    time.sleep(60)  # HELD


hold()
"""


async def test_the_locals_of_a_running_process_are_shown_by_the_value_rules():
    target = subprocess.Popen([sys.executable, "-c", HOLDER], stdout=subprocess.PIPE)
    try:
        assert target.stdout.readline() == b"holding\n"
        time.sleep(0.2)  # into the sleep
        async with Client(build_server("observe")) as client:
            result = await client.call_tool("attach", {"pid": target.pid})
            assert not result.is_error, result.content[0].text
            result = await client.call_tool("get_stacks", {"locals": True})
            assert not result.is_error, result.content[0].text
            (thread,) = json.loads(result.content[0].text)["items"]
            frame = next(frame for frame in thread["frames"] if frame["function"] == "hold")
            shown = {variable["name"]: variable["value"] for variable in frame["locals"]}
        assert shown["a_float"] == "2.5"
        assert (shown["a_true"], shown["a_false"], shown["a_none"]) == ("True", "False", "None")
        assert (shown["a_str"], shown["a_small_int"]) == ('"text"', "42")
        assert shown["a_huge_int"] == "+bigint"
        assert (
            shown["a_list"] == '[1, "two"]' and shown["a_dict"] == '{"k": 1}' and shown["a_tuple"] == "(1, 2)"
        )
        for name, kind in (("some_bytes", "bytes"), ("a_set", "set"), ("an_order", "Order")):
            assert shown[name].startswith(f"<{kind} at 0x"), (name, shown[name])
        assert target.poll() is None
    finally:
        target.kill()
        target.wait()
        target.stdout.close()


async def test_a_target_that_made_itself_undumpable_is_still_read_with_cap_sys_ptrace():
    # Without the capability the kernel refuses, even to the target's own user: measured
    # outside the tests, which run as root with CAP_SYS_PTRACE.
    undumpable = (
        "import ctypes, time\n"
        "ctypes.CDLL(None).prctl(4, 0)  # PR_SET_DUMPABLE\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    target = subprocess.Popen([sys.executable, "-c", undumpable], stdout=subprocess.PIPE)
    try:
        assert target.stdout.readline() == b"ready\n"
        async with Client(build_server("observe")) as client:
            result = await client.call_tool("attach", {"pid": target.pid})
            assert not result.is_error, result.content[0].text
            assert json.loads(result.content[0].text)["capabilities"]["stacks"] == {"available": True}
    finally:
        target.kill()
        target.wait()
        target.stdout.close()
