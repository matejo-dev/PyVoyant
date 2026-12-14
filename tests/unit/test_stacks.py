import sys
import time

import pytest

from pyvoyant import host
from pyvoyant import stacks as stacks_module
from pyvoyant.errors import ToolFailure
from pyvoyant.run import Completed
from pyvoyant.stacks import ATTEMPTS, StackReader, run_py_spy
from pyvoyant.values import MAX_VARIABLES, REDACTED, Redactor

from .conftest import RECORDED, FakePySpy


async def read(stacks, **options):
    options = {"with_locals": False, "max_frames": 50, "redactor": Redactor(), **options}
    return await stacks.read(7, **options)


async def test_threads_are_mapped_to_the_contract_shape(stacks):
    main, spin, unnamed = await read(stacks)
    assert main == {
        "osThreadId": 7,
        "name": "MainThread",
        "idle": True,
        "holdsGil": False,
        "frames": [
            {"function": "take_twice", "file": "/srv/hang.py", "line": 34},
            {"function": "deadlock", "file": "/srv/hang.py", "line": 41},
            {"function": "<module>", "file": "/srv/hang.py", "line": 80},
        ],
    }
    assert (spin["idle"], spin["holdsGil"]) == (False, True)
    # What the reader does not know is left out, not sent as null.
    # Without the OS thread id the reader cannot tell idle from running: no claim is made.
    assert unnamed == {"holdsGil": False, "frames": []}


async def test_the_target_is_never_suspended_and_locals_are_read_only_on_request(stacks, py_spy):
    await read(stacks)
    await read(stacks, with_locals=True)
    assert py_spy.calls == [
        ["dump", "--pid", "7", "--nonblocking", "--json"],
        ["dump", "--pid", "7", "--nonblocking", "--json", "--locals"],
    ]


async def test_locals_keep_their_order_mark_arguments_and_are_redacted_by_name(stacks):
    main = (await read(stacks, with_locals=True))[0]
    assert main["frames"][0]["locals"] == [
        {"name": "lock", "value": "<_thread.lock at 0x7f01>", "argument": True},
        {"name": "order_id", "value": "42", "argument": True},
        {"name": "customer", "value": '"acme"'},
        {"name": "api_token", "value": REDACTED},
        {"name": "headers", "value": REDACTED},
    ]
    assert main["frames"][1]["locals"] == []


async def test_frames_and_variables_beyond_the_bounds_are_cut_and_the_cut_is_marked():
    many = [{"name": f"v{i}", "addr": i, "arg": False, "repr": str(i)} for i in range(MAX_VARIABLES + 1)]
    frames = [{"name": f"f{i}", "filename": "a.py", "line": i, "locals": many} for i in range(3)]
    stacks = StackReader(FakePySpy(threads=[{**RECORDED[0], "frames": frames}]))
    (thread,) = await read(stacks, with_locals=True, max_frames=2)
    assert [f["function"] for f in thread["frames"]] == ["f0", "f1"]  # innermost kept
    assert thread["framesTruncated"] is True
    assert len(thread["frames"][0]["locals"]) == MAX_VARIABLES
    assert thread["frames"][0]["localsTruncated"] is True
    (whole,) = await read(stacks, max_frames=3)
    assert "framesTruncated" not in whole


async def test_a_read_that_fails_midway_is_tried_again(stacks, py_spy):
    py_spy.script = [(1, "", "Error: Failed to copy memory\n"), TimeoutError()]
    assert len(await read(stacks)) == 3
    assert len(py_spy.calls) == 3


async def test_a_read_that_keeps_failing_explains_why_and_what_is_needed(stacks, py_spy):
    py_spy.failure = "Error: Permission denied (os error 13)\n\nReason: EPERM\n"
    with pytest.raises(ToolFailure) as failure:
        await read(stacks)
    assert "process 7" in str(failure.value)
    assert "Reason: EPERM" in str(failure.value)
    assert host.READ_ACCESS in str(failure.value)  # what this platform needs
    assert len(py_spy.calls) == ATTEMPTS


async def test_a_reader_that_never_answers_or_says_nothing_still_gets_an_explanation(stacks, py_spy):
    py_spy.script = [TimeoutError()] * ATTEMPTS
    with pytest.raises(ToolFailure, match="no answer in"):
        await read(stacks)
    py_spy.failure = ""
    with pytest.raises(ToolFailure, match="no explanation given"):
        await read(stacks)


async def test_output_that_is_not_json_is_a_failure_not_a_crash(stacks, py_spy):
    py_spy.script = [(0, "Thread 7 (idle)", "")]
    with pytest.raises(ToolFailure, match="not JSON"):
        await read(stacks)


async def test_the_trial_read_reports_the_python_version(stacks, py_spy):
    assert await stacks.probe(7) == "3.12.8"
    assert py_spy.calls == [["dump", "--pid", "7", "--nonblocking"]]
    py_spy.text = "Thread 7 (idle)\n"
    assert await stacks.probe(7) is None


async def test_a_reader_that_cannot_be_started_is_explained(monkeypatch):
    monkeypatch.setattr("pyvoyant.stacks._py_spy", lambda: "/nonexistent/py-spy")
    with pytest.raises(ToolFailure, match="could not be started"):
        await run_py_spy(["--version"])


async def test_the_installed_reader_is_the_pinned_one():
    code, out, _ = await run_py_spy(["--version"])
    assert (code, out.strip()) == (0, "py-spy 0.4.4")


async def test_a_reader_of_another_version_is_refused_once_and_named(monkeypatch):
    asked = []

    async def answer(command, **_):
        asked.append(command)
        return Completed(0, "py-spy 0.3.14\n", "")

    monkeypatch.setattr(stacks_module, "_refused", {})
    monkeypatch.setattr(stacks_module, "_py_spy", lambda: "/usr/bin/py-spy")
    monkeypatch.setattr(stacks_module, "run", answer)
    for _ in range(2):
        refused = r"reads py-spy 0\.4\.x, and /usr/bin/py-spy answers 'py-spy 0\.3\.14'"
        with pytest.raises(ToolFailure, match=refused):
            await run_py_spy(["dump", "--pid", "7"])
    assert asked == [["/usr/bin/py-spy", "--version"]]  # asked once, never run to read


async def test_a_reader_of_the_parsed_version_runs(monkeypatch):
    asked = []

    async def answer(command, **_):
        asked.append(command)
        return Completed(0, "py-spy 0.4.9\n" if command[-1] == "--version" else "read", "")

    monkeypatch.setattr(stacks_module, "_refused", {})
    monkeypatch.setattr(stacks_module, "_py_spy", lambda: "py-spy")
    monkeypatch.setattr(stacks_module, "run", answer)
    assert await run_py_spy(["dump"]) == (0, "read", "")
    assert await run_py_spy(["dump"]) == (0, "read", "")
    assert asked == [["py-spy", "--version"], ["py-spy", "dump"], ["py-spy", "dump"]]


async def test_a_reader_that_hangs_is_ended_at_the_time_limit(monkeypatch):
    monkeypatch.setattr("pyvoyant.stacks._py_spy", lambda: sys.executable)
    monkeypatch.setitem(stacks_module._refused, sys.executable, None)  # not asked for its version
    monkeypatch.setattr("pyvoyant.stacks.READ_TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await run_py_spy(["-c", "import time; time.sleep(60)"])
    assert time.monotonic() - started < 10  # the child was killed, not waited for
