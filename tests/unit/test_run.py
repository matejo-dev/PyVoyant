import sys
import time

import pytest

from pyvoyant.errors import ToolFailure
from pyvoyant.run import STDERR_TAIL, run


async def python(code, **limits):
    limits = {"timeout": 10.0, "limit": 1000, **limits}
    return await run([sys.executable, "-c", code], **limits)


async def test_output_and_exit_code_are_returned():
    done = await python("import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)")
    assert (done.code, done.out.strip(), done.err.strip()) == (3, "out", "err")


async def test_a_program_that_writes_too_much_is_killed_and_nothing_is_kept():
    started = time.monotonic()
    with pytest.raises(ToolFailure, match="more than 1000 bytes"):
        await python("import sys\nwhile True: sys.stdout.write('x' * 4096)")
    assert time.monotonic() - started < 10


async def test_only_the_tail_of_stderr_is_kept_and_a_flood_there_does_not_block():
    done = await python("import sys; sys.stderr.write('a' * 1_000_000 + 'END')")
    assert done.code == 0
    assert len(done.err) == STDERR_TAIL and done.err.endswith("END")


async def test_a_program_that_hangs_is_killed_at_the_time_limit():
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await python("import time; time.sleep(60)", timeout=0.5)
    assert time.monotonic() - started < 10


async def test_a_program_that_cannot_be_started_is_explained():
    with pytest.raises(ToolFailure, match="could not be started"):
        await run(["/nonexistent/program"], timeout=1, limit=1)


def _ended(pid: int) -> bool:
    """No such process, or one that has exited and that nobody has reaped yet."""
    if sys.platform == "win32":
        from pyvoyant import winapi

        handle = winapi.open_handle(pid, winapi.SYNCHRONIZE)
        if handle is None:
            return True
        try:
            return not winapi.running(handle)
        finally:
            winapi.close(handle)
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] == "Z"
    except (FileNotFoundError, ProcessLookupError):  # gone between the open and the read
        return True


def _gone(pid: int, seconds: float = 2.0) -> bool:
    """Ended within ``seconds``.

    A process killed while holding a pipe closes it before it has finished exiting: on a
    busy machine it was seen still running ("R") for up to 20 ms after its pipe ended.
    """
    deadline = time.monotonic() + seconds
    while not _ended(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


# The program starts a child that holds its stdout and stderr, and goes on only once the
# child has recorded its own pid: the caller may kill everything as soon as the output
# starts. subprocess rather than fork, so that the same test runs on Windows.
LEAVE_A_CHILD = """
import os, subprocess, sys, time
CHILD = '''
import os, sys, time
with open(sys.argv[1] + ".part", "w") as record:
    record.write(str(os.getpid()))
os.rename(sys.argv[1] + ".part", sys.argv[1])
{child}
'''
subprocess.Popen([sys.executable, "-S", "-c", CHILD, sys.argv[1]], stdout=sys.stdout, stderr=sys.stderr)
while not os.path.exists(sys.argv[1]):
    time.sleep(0.01)
{parent}
"""


@pytest.mark.parametrize(
    ("child", "parent", "expected"),
    [
        # The program exits at once; its child keeps the pipe open and writes forever.
        ("while True: sys.stdout.write('y' * 4096); sys.stdout.flush()", "sys.exit(0)", ToolFailure),
        # The program exits at once; its child keeps the pipe open and stays silent.
        ("time.sleep(60)", "sys.exit(0)", TimeoutError),
        # The program hangs, and so does its child.
        ("time.sleep(60)", "time.sleep(60)", TimeoutError),
    ],
)
async def test_children_left_holding_the_pipes_are_killed_and_never_keep_the_caller(
    tmp_path, child, parent, expected
):
    record = tmp_path / "child"
    code = LEAVE_A_CHILD.format(child=child, parent=parent)
    started = time.monotonic()
    with pytest.raises(expected):
        # -S keeps coverage out: killed while writing its data, the program would leave
        # a half-written file behind.
        await run([sys.executable, "-S", "-c", code, str(record)], timeout=1.0, limit=1000)
    assert time.monotonic() - started < 5
    assert _gone(int(record.read_text()))
